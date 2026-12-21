import 'dart:math' as math;
import 'dart:ui';

import '../../core/api/models.dart';

/// Computed positions (scene coordinates) for each node.
class GraphLayout {
  GraphLayout(this.positions, this.size);
  final Map<String, Offset> positions;
  final Size size;
}

/// Deterministic force-directed layout (Fruchterman–Reingold).
///
/// Nodes start grouped by module (or by `groupOf`), so modules tend to
/// show up as clusters.
GraphLayout layoutGraph(
  List<GraphNode> nodes,
  List<GraphEdge> edges, {
  int iterations = 120,
  int seed = 7,
  String Function(GraphNode)? groupOf,
}) {
  final group = groupOf ?? (GraphNode n) => n.module;
  final n = nodes.length;
  if (n == 0) return GraphLayout({}, const Size(400, 300));
  final side = math.max(300.0, math.sqrt(n) * 190);
  final rng = math.Random(seed);
  final modules = nodes.map(group).toSet().toList()..sort();
  final centers = <String, Offset>{
    for (var i = 0; i < modules.length; i++)
      modules[i]: Offset(
        side / 2 + math.cos(2 * math.pi * i / modules.length) * side * 0.32,
        side / 2 + math.sin(2 * math.pi * i / modules.length) * side * 0.32,
      ),
  };
  final index = {for (var i = 0; i < n; i++) nodes[i].id: i};
  final pos = List<Offset>.generate(n, (i) {
    final c = centers[group(nodes[i])]!;
    return c +
        Offset(
          (rng.nextDouble() - 0.5) * side * 0.25,
          (rng.nextDouble() - 0.5) * side * 0.25,
        );
  });
  final links = [
    for (final e in edges)
      if (index.containsKey(e.source) && index.containsKey(e.target))
        (index[e.source]!, index[e.target]!),
  ];

  final area = side * side;
  final k = math.sqrt(area / n) * 0.9;
  var temp = side / 8;
  final cool = temp / (iterations + 1);
  final disp = List<Offset>.filled(n, Offset.zero);

  for (var it = 0; it < iterations; it++) {
    for (var i = 0; i < n; i++) {
      disp[i] = Offset.zero;
    }
    for (var i = 0; i < n; i++) {
      for (var j = i + 1; j < n; j++) {
        var d = pos[i] - pos[j];
        var dist = d.distance;
        if (dist < 0.01) {
          d = Offset(rng.nextDouble() - 0.5, rng.nextDouble() - 0.5);
          dist = d.distance + 0.01;
        }
        final f = (k * k) / dist;
        final push = d / dist * f;
        disp[i] += push;
        disp[j] -= push;
      }
    }
    for (final (a, b) in links) {
      final d = pos[a] - pos[b];
      final dist = math.max(d.distance, 0.01);
      final f = (dist * dist) / k;
      final pull = d / dist * f;
      disp[a] -= pull;
      disp[b] += pull;
    }
    for (var i = 0; i < n; i++) {
      // Weak attraction towards the module center to keep the clusters.
      final c = centers[group(nodes[i])]!;
      disp[i] += (c - pos[i]) * 0.05;
      final len = math.max(disp[i].distance, 0.01);
      final step = math.min(len, temp);
      pos[i] = pos[i] + disp[i] / len * step;
      pos[i] = Offset(
        pos[i].dx.clamp(20.0, side - 20),
        pos[i].dy.clamp(20.0, side - 20),
      );
    }
    temp -= cool;
  }
  _separateLabels(pos);
  // Crops to the bounding box (with a margin for labels) so the graph fills the scene.
  var minX = pos.first.dx,
      maxX = pos.first.dx,
      minY = pos.first.dy,
      maxY = pos.first.dy;
  for (final o in pos) {
    minX = math.min(minX, o.dx);
    maxX = math.max(maxX, o.dx);
    minY = math.min(minY, o.dy);
    maxY = math.max(maxY, o.dy);
  }
  const pad = 90.0;
  final shift = Offset(pad - minX, pad - minY);
  return GraphLayout({
    for (var i = 0; i < n; i++) nodes[i].id: pos[i] + shift,
  }, Size(maxX - minX + pad * 2, maxY - minY + pad * 2));
}

/// Pushes apart nodes whose labels (about [labelWidth] wide, [labelHeight] high) would overlap.
void _separateLabels(
  List<Offset> pos, {
  double labelWidth = 150,
  double labelHeight = 44,
  int passes = 60,
}) {
  for (var pass = 0; pass < passes; pass++) {
    var moved = false;
    for (var i = 0; i < pos.length; i++) {
      for (var j = i + 1; j < pos.length; j++) {
        final dx = pos[i].dx - pos[j].dx;
        final dy = pos[i].dy - pos[j].dy;
        if (dx.abs() >= labelWidth || dy.abs() >= labelHeight) continue;
        moved = true;
        // Separate along the axis with the smaller penetration ratio; ties go downwards.
        if ((labelWidth - dx.abs()) / labelWidth <
            (labelHeight - dy.abs()) / labelHeight) {
          final push = (labelWidth - dx.abs()) / 2 + 1;
          final sign = dx >= 0 ? 1.0 : -1.0;
          pos[i] += Offset(sign * push, 0);
          pos[j] -= Offset(sign * push, 0);
        } else {
          final push = (labelHeight - dy.abs()) / 2 + 1;
          final sign = dy >= 0 ? 1.0 : -1.0;
          pos[i] += Offset(0, sign * push);
          pos[j] -= Offset(0, sign * push);
        }
      }
    }
    if (!moved) break;
  }
}

/// Module graph: one node per module and aggregated edges.
///
/// In the project view (nodes carry a state path) modules are keyed by state and module, and the
/// edges are aggregated from the node edges so cross-state links keep their kind.
(List<GraphNode>, List<GraphEdge>) moduleGraph(DependencyGraph g) {
  if (g.nodes.any((n) => n.statePath.isNotEmpty)) return _stateModuleGraph(g);
  final mods = <String>{};
  for (final n in g.nodes) {
    mods.add(n.kind == 'module' ? n.id : n.module);
  }
  for (final e in g.moduleEdges) {
    mods
      ..add(e.source)
      ..add(e.target);
  }
  final nodes = [
    for (final m in (mods.toList()..sort()))
      GraphNode(
        id: m,
        kind: 'module',
        name: m,
        module: m,
        instances: g.nodes
            .where((n) => n.module == m && n.kind != 'module')
            .length,
      ),
  ];
  final edges = [
    for (final e in g.moduleEdges)
      GraphEdge(source: e.source, target: e.target),
  ];
  return (nodes, edges);
}

(List<GraphNode>, List<GraphEdge>) _stateModuleGraph(DependencyGraph g) {
  String keyOf(GraphNode n) => '${n.statePath}::${n.module}';
  final byId = {for (final n in g.nodes) n.id: n};
  final counts = <String, int>{};
  final members = <String, GraphNode>{};
  for (final n in g.nodes) {
    counts[keyOf(n)] = (counts[keyOf(n)] ?? 0) + 1;
    members.putIfAbsent(keyOf(n), () => n);
  }
  final nodes = [
    for (final k in (counts.keys.toList()..sort()))
      GraphNode(
        id: k,
        kind: 'module',
        name: members[k]!.module,
        module: members[k]!.module,
        statePath: members[k]!.statePath,
        instances: counts[k]!,
      ),
  ];
  final kinds = <(String, String), String>{};
  for (final e in g.edges) {
    final a = byId[e.source], b = byId[e.target];
    if (a == null || b == null || keyOf(a) == keyOf(b)) continue;
    final pair = (keyOf(a), keyOf(b));
    final prev = kinds[pair];
    kinds[pair] = prev == 'cross_state' || e.kind == 'cross_state'
        ? 'cross_state'
        : (prev == 'declared' || e.kind == 'declared'
              ? 'declared'
              : 'inferred');
  }
  return (
    nodes,
    [
      for (final e in kinds.entries)
        GraphEdge(source: e.key.$1, target: e.key.$2, kind: e.value),
    ],
  );
}
