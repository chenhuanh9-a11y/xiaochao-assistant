(function(root, factory) {
  "use strict";
  if (typeof module === "object" && module.exports) module.exports = factory();
  else root.NightmareRouteDraft = factory();
})(typeof self !== "undefined" ? self : this, function() {
  "use strict";

  // Both the worker and the WebView fallback use the same graph and entrance policy.
  function solve(model, floors, stairs, points, missing) {
    return missing.map(function(to) {
      try { return model.findPath(floors, stairs, points[to - 1], points[to]); }
      catch (error) {
        // Only the planner's no-path outcome is a recoverable break. Bad map data
        // or an invalid target must never become a new start by accident.
        if (error.message !== "这两个位置之间没有已确认的通路，请调整目标或必经道路" &&
            error.message !== "这张图的跨层楼梯尚未核实，暂时只能规划同层路线") throw error;
        return { error: error.message };
      }
    });
  }
  function samePoint(a, b) { return !!a && !!b && a.floor === b.floor && a.cell === b.cell; }
  function key(a, b) { return a.floor + ":" + a.cell + ">" + b.floor + ":" + b.cell; }

  // At fit zoom a grid cell can be smaller than a physical pixel. Resolve
  // rounding only for a unique, directly reachable, verified road landing.
  function snapLanding(model, floors, stairs, point, world, pixelsPerUnit) {
    var nav = floors[point.floor];
    if (point.kind !== "via" || !nav || !(pixelsPerUnit > 0) || nav.step * pixelsPerUnit >= 1) return point;
    var tolerance = Math.min(nav.step * 1.5, .501 / pixelsPerUnit);
    var current = model.location(nav, point.cell), candidate = null, ambiguous = false;
    function valid(p) { return p && floors[p.floor] && Number.isInteger(p.cell) && floors[p.floor].edges[p.cell]; }
    stairs.forEach(function(link) {
      if (link.kind !== "stairs" || link.verified !== true || !(link.cost > 0) || !isFinite(link.cost) ||
          !valid(link.from) || !valid(link.to) || link.from.floor === link.to.floor) return;
      var landing = link.from.floor === point.floor ? link.from : link.to;
      if (landing.floor !== point.floor) return;
      if (landing.cell === point.cell) { ambiguous = true; return; }
      var pos = model.location(nav, landing.cell);
      if (Math.abs(pos.x - world.x) > tolerance || Math.abs(pos.y - world.y) > tolerance ||
          Math.abs(pos.x - current.x) > nav.step || Math.abs(pos.y - current.y) > nav.step ||
          !model.lineClear(nav, point.cell, landing.cell) || !model.lineClear(nav, landing.cell, point.cell)) return;
      var exact = model.pointAt(nav, point.floor, pos.x, pos.y);
      if (!samePoint(exact, landing) || exact.kind !== "via") return;
      if (candidate && !samePoint(candidate, exact)) ambiguous = true;
      candidate = exact;
    });
    return candidate && !ambiguous ? candidate : point;
  }

  // One instance per open template. Keep only the last completed draft, including
  // its unreachable pairs. Direction matters. Colour and numbering follow the
  // current visits, never the previous order.
  function create(model, floors) {
    var previous = new Map(), limit = model.floors.join(",") === "1,2" ? 512 : 128;
    function prepare(points, joinAt) {
      if (!Array.isArray(points) || points.length > limit) throw Error("一张地图最多添加" + limit + "个点");
      var next = new Map(), missing = [], legs = [];
      points.forEach(function(p, i) {
        var nav = floors[p.floor];
        if (!nav || !Number.isInteger(p.cell) || !nav.edges[p.cell]) throw Error("第" + (i + 1) + "个位置不在道路上，请调整后保存。");
        if (p.start != null && typeof p.start !== "boolean") throw Error("起点标记无效");
        if (p.color != null && !/^#[0-9a-f]{6}$/i.test(p.color)) throw Error("线段颜色无效");
        if (!i || (p.start === true && i !== joinAt)) return;
        var id = key(points[i - 1], p);
        legs[i] = id;
        if (next.has(id)) return;
        if (!previous.has(id)) missing.push(i);
        next.set(id, previous.get(id));
      });
      function collect() {
        var segments = [], gaps = [], cost = 0;
        legs.forEach(function(id, i) {
          var result = next.get(id);
          if (!result) return;
          if (result.error) { gaps.push(i); return; }
          cost += result.cost;
          segments.push({ from: i - 1, to: i, cells: result.cells, cost: result.cost, color: points[i].color });
        });
        return { segments: segments, cost: cost, gaps: gaps };
      }
      function finish(results) {
        var invalid = "规划结果不完整，请重试。";
        if (!Array.isArray(results) || results.length !== missing.length) throw Error(invalid);
        missing.forEach(function(to, index) {
          var result = results[index], cells = result && result.cells;
          if (!result || (!result.error && (!Array.isArray(cells) || !samePoint(cells[0], points[to - 1]) ||
              !samePoint(cells[cells.length - 1], points[to]) || !Number.isFinite(result.cost) || result.cost < 0))) throw Error(invalid);
          next.set(legs[to], result);
        });
        var draft = collect();
        previous = next;
        if (draft.gaps.length) {
          var to = draft.gaps[0];
          return { preview: { segments: draft.segments }, gaps: draft.gaps, error: "第" + to + "段：" + next.get(legs[to]).error };
        }
        return { route: { segments: draft.segments, cost: draft.cost } };
      }
      return { missing: missing, joinAt: joinAt, preview: { segments: collect().segments }, finish: finish };
    }
    // A leg's walk is immutable. Reuse its geometry while appending points,
    // even when a cross-floor walk visits the same floor more than once.
    // Ribbon offsets still depend on every leg, its order, colour and zoom.
    var vertices = new WeakMap(), ribbons = {};
    function drawing(segments, floor, color, width) {
      var nav = floors[floor], legs = [], cached = ribbons[floor];
      segments.forEach(function(segment) {
        var shapes = vertices.get(segment.cells);
        if (!shapes) { shapes = {}; vertices.set(segment.cells, shapes); }
        if (!shapes[floor]) {
          shapes[floor] = model.floorPaths({ segments: [segment] }, floor).map(function(cells) {
            return model.straightPath(nav, cells);
          });
        }
        shapes[floor].forEach(function(path) {
          legs.push({ vertices: path, color: segment.color || color, from: segment.from, to: segment.to });
        });
      });
      if (cached && cached.width === width && cached.legs.length === legs.length && legs.every(function(leg, i) {
        var old = cached.legs[i];
        return old.vertices === leg.vertices && old.color === leg.color && old.from === leg.from && old.to === leg.to;
      })) return cached;
      var strokes = model.strokePaths(nav, legs, width, nav._ribbonPaintEdges);
      return ribbons[floor] = { width: width, legs: legs, strokes: strokes };
    }
    return { prepare: prepare, drawing: drawing, limit: limit };
  }
  return { create: create, solve: solve, samePoint: samePoint, snapLanding: snapLanding };
});
