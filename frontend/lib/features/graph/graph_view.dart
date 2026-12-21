import 'dart:math' as math;

import 'package:material_ui/material_ui.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';

import '../../core/api/models.dart';
import '../../core/providers.dart';
import '../../core/state_ref.dart';
import '../../shared/theme.dart';
import '../../shared/widgets.dart';
import 'layout.dart';
import '../../l10n/app_strings.dart';

const int kMaxGraphNodes = 600;

/// Node id without the state-path prefix the project graph adds (`path::id`).
String shortId(String id) =>
    id.contains('::') ? id.substring(id.indexOf('::') + 2) : id;

class GraphTab extends ConsumerWidget {
  const GraphTab({super.key, required this.stateRef, required this.version});
  final StateRef stateRef;
  final String version;

  @override
  Widget build(BuildContext context, WidgetRef ref) {
    final notifier = ref.read(graphOptionsProvider(stateRef.project).notifier);
    final opts = ref.watch(graphOptionsProvider(stateRef.project));
    final key = (stateRef, version);
    final Widget body = opts.wholeProject
        ? AsyncView<ProjectGraph>(
            value: ref.watch(projectGraphProvider(stateRef)),
            onRetry: () => ref.invalidate(projectGraphProvider(stateRef)),
            builder: (p) => DependencyGraphView(
              key: const ValueKey('project'),
              graph: p.graph,
              project: p,
              options: opts,
              onOptionsChanged: (o) => notifier.update((_) => o),
            ),
          )
        : AsyncView<DependencyGraph>(
            value: ref.watch(graphProvider(key)),
            onRetry: () => ref.invalidate(graphProvider(key)),
            builder: (g) => DependencyGraphView(
              key: const ValueKey('state'),
              graph: g,
              options: opts,
              onOptionsChanged: (o) => notifier.update((_) => o),
            ),
          );
    return Column(
      children: [
        Align(
          alignment: Alignment.centerLeft,
          child: Padding(
            padding: const EdgeInsets.only(bottom: 8),
            child: SegmentedButton<bool>(
              segments: [
                ButtonSegment(
                  value: false,
                  label: Text(context.s.graphScopeState),
                  icon: const Icon(Icons.dns_outlined),
                ),
                ButtonSegment(
                  value: true,
                  label: Text(context.s.graphScopeProject),
                  icon: const Icon(Icons.layers_outlined),
                ),
              ],
              selected: {opts.wholeProject},
              onSelectionChanged: (s) =>
                  notifier.update((o) => o.copyWith(wholeProject: s.first)),
            ),
          ),
        ),
        Expanded(child: body),
      ],
    );
  }
}

/// Interactive graph (zoom/pan, selection, module, state and text filters).
class DependencyGraphView extends StatefulWidget {
  const DependencyGraphView({
    super.key,
    required this.graph,
    this.project,
    this.options = const GraphOptions(),
    this.onOptionsChanged,
  });
  final DependencyGraph graph;

  /// Set when the graph is the joined view of several states.
  final ProjectGraph? project;
  final GraphOptions options;
  final ValueChanged<GraphOptions>? onOptionsChanged;

  @override
  State<DependencyGraphView> createState() => _DependencyGraphViewState();
}

class _DependencyGraphViewState extends State<DependencyGraphView> {
  late GraphOptions opts = widget.options;
  bool moduleMode = false;
  bool groupByState = false;
  String? moduleFilter;
  String? stateFilter;
  String query = '';
  String? selected;
  String? _hovered;
  Offset _hoverAt = Offset.zero;
  final _tc = TransformationController();
  GraphLayout? _layout;
  List<GraphNode> _nodes = const [];
  List<GraphEdge> _edges = const [];
  bool _truncated = false;
  String? _key;
  String? _fitKey;

  List<String> get _modules =>
      (widget.graph.nodes.map((n) => n.module).toSet().toList()..sort());
  List<String> get _states =>
      (widget.graph.nodes
          .map((n) => n.statePath)
          .where((p) => p.isNotEmpty)
          .toSet()
          .toList()
        ..sort());
  int get _contextCount => widget.graph.nodes.where((n) => n.context).length;
  bool _drawn(String kind) => _edges.any((e) => e.kind == kind);
  bool _hasEdges(String kind) => widget.graph.edges.any((e) => e.kind == kind);

  void _setOpts(GraphOptions o) {
    setState(() => opts = o);
    widget.onOptionsChanged?.call(o);
  }

  void _compute() {
    var nodes = widget.graph.nodes;
    var edges = widget.graph.edges;
    if (!opts.showContext) nodes = nodes.where((n) => !n.context).toList();
    if (!opts.showInferred) {
      edges = edges.where((e) => e.kind != 'inferred').toList();
    }
    final visible = nodes.map((n) => n.id).toSet();
    edges = edges
        .where((e) => visible.contains(e.source) && visible.contains(e.target))
        .toList();
    if (moduleMode) {
      if (stateFilter != null) {
        nodes = nodes.where((n) => n.statePath == stateFilter).toList();
        final ids = nodes.map((n) => n.id).toSet();
        edges = edges
            .where((e) => ids.contains(e.source) && ids.contains(e.target))
            .toList();
      }
      (nodes, edges) = moduleGraph(
        DependencyGraph(
          nodes: nodes,
          edges: edges,
          moduleEdges: widget.graph.moduleEdges,
        ),
      );
    } else if (moduleFilter != null || stateFilter != null) {
      final keep = nodes
          .where(
            (n) =>
                (moduleFilter == null || n.module == moduleFilter) &&
                (stateFilter == null || n.statePath == stateFilter),
          )
          .map((n) => n.id)
          .toSet();
      final withNeighbors = {
        ...keep,
        for (final e in edges)
          if (keep.contains(e.source) || keep.contains(e.target)) ...[
            e.source,
            e.target,
          ],
      };
      nodes = nodes.where((n) => withNeighbors.contains(n.id)).toList();
      edges = edges
          .where(
            (e) =>
                withNeighbors.contains(e.source) &&
                withNeighbors.contains(e.target),
          )
          .toList();
    }
    _truncated = nodes.length > kMaxGraphNodes;
    if (_truncated) {
      nodes = nodes.take(kMaxGraphNodes).toList();
      final ids = nodes.map((n) => n.id).toSet();
      edges = edges
          .where((e) => ids.contains(e.source) && ids.contains(e.target))
          .toList();
    }
    _nodes = nodes;
    _edges = edges;
    _layout = layoutGraph(
      nodes,
      edges,
      iterations: nodes.length > 250 ? 70 : 120,
      groupOf: groupByState && !moduleMode ? (n) => n.statePath : null,
    );
    _key =
        '$moduleMode|$moduleFilter|$stateFilter|$groupByState|${opts.showContext}|${opts.showInferred}';
    selected = null;
    _fitKey = null;
  }

  Widget _toolbar(BuildContext context) {
    final s = context.s;
    final project = widget.project;
    final hidden = opts.showContext ? 0 : _contextCount;
    return Padding(
      padding: const EdgeInsets.only(bottom: 8),
      child: Wrap(
        spacing: 12,
        runSpacing: 8,
        crossAxisAlignment: WrapCrossAlignment.center,
        children: [
          SegmentedButton<bool>(
            segments: [
              ButtonSegment(
                value: false,
                label: Text(s.resources),
                icon: const Icon(Icons.hub_outlined),
              ),
              ButtonSegment(
                value: true,
                label: Text(s.modulesTitle),
                icon: const Icon(Icons.account_tree_outlined),
              ),
            ],
            selected: {moduleMode},
            onSelectionChanged: (v) => setState(() => moduleMode = v.first),
          ),
          if (!moduleMode)
            DropdownButton<String?>(
              value: moduleFilter,
              hint: Text(s.allModules),
              items: [
                DropdownMenuItem(value: null, child: Text(s.allModules)),
                for (final m in _modules)
                  DropdownMenuItem(value: m, child: Text(m)),
              ],
              onChanged: (v) => setState(() => moduleFilter = v),
            ),
          if (project != null) ...[
            DropdownButton<String?>(
              value: stateFilter,
              hint: Text(s.graphAllStates),
              items: [
                DropdownMenuItem(value: null, child: Text(s.graphAllStates)),
                for (final p in _states)
                  DropdownMenuItem(value: p, child: Text(p)),
              ],
              onChanged: (v) => setState(() => stateFilter = v),
            ),
            if (!moduleMode)
              FilterChip(
                label: Text(s.graphGroupByState),
                selected: groupByState,
                onSelected: (v) => setState(() => groupByState = v),
              ),
          ],
          if (_contextCount > 0)
            FilterChip(
              label: Text(
                hidden > 0
                    ? '${s.graphContextToggle} (${s.graphContextHidden(hidden)})'
                    : s.graphContextToggle,
              ),
              selected: opts.showContext,
              onSelected: (v) => _setOpts(opts.copyWith(showContext: v)),
            ),
          if (_hasEdges('inferred'))
            FilterChip(
              label: Text(s.graphInferredToggle),
              selected: opts.showInferred,
              onSelected: (v) => _setOpts(opts.copyWith(showInferred: v)),
            ),
          SizedBox(
            width: 220,
            child: TextField(
              decoration: InputDecoration(
                prefixIcon: const Icon(Icons.search),
                hintText: s.highlightHint,
                isDense: true,
                border: const OutlineInputBorder(),
              ),
              onChanged: (v) => setState(() => query = v.toLowerCase()),
            ),
          ),
          Text(
            s.graphCounts(_nodes.length, _edges.length),
            style: Theme.of(context).textTheme.bodySmall,
          ),
          if (project != null)
            Tag(
              s.graphStatesShown(project.statesIncluded, project.statesTotal),
            ),
          if (project != null && project.truncated)
            Tag(
              s.graphTruncatedOf(widget.graph.nodes.length, project.nodesTotal),
              color: Palette.modified,
            ),
          if (_truncated && !moduleMode)
            Tag(s.graphTruncated(kMaxGraphNodes), color: Palette.modified),
        ],
      ),
    );
  }

  Widget _skipped(BuildContext context) {
    final skipped = widget.project?.statesSkipped ?? const <SkippedState>[];
    if (skipped.isEmpty) return const SizedBox.shrink();
    final s = context.s;
    return Padding(
      padding: const EdgeInsets.only(bottom: 8),
      child: Wrap(
        spacing: 8,
        runSpacing: 4,
        crossAxisAlignment: WrapCrossAlignment.center,
        children: [
          Text(
            s.graphSkippedTitle,
            style: Theme.of(context).textTheme.labelMedium,
          ),
          for (final k in skipped)
            Tag(
              '${k.path} · ${s.graphSkippedReason(k.reason)}',
              color: Palette.modified,
            ),
        ],
      ),
    );
  }

  Widget _legend(BuildContext context, ColorScheme cs) {
    final s = context.s;
    Widget item(String kind, Color color, String label) => Row(
      mainAxisSize: MainAxisSize.min,
      children: [
        CustomPaint(
          size: const Size(32, 10),
          painter: _EdgeSamplePainter(kind, color),
        ),
        const SizedBox(width: 4),
        Text(label, style: const TextStyle(fontSize: 11)),
      ],
    );
    return Wrap(
      spacing: 14,
      children: [
        item('declared', cs.outline, s.graphLegendDeclared),
        if (_drawn('inferred'))
          item('inferred', cs.outline, s.graphLegendInferred),
        if (_drawn('cross_state'))
          item('cross_state', cs.tertiary, s.graphLegendCrossState),
      ],
    );
  }

  @override
  Widget build(BuildContext context) {
    if (widget.graph.nodes.isEmpty) {
      return Center(child: Text(context.s.graphNoResources));
    }
    if (stateFilter != null && !_states.contains(stateFilter)) {
      stateFilter = null;
    }
    if (_layout == null ||
        _key !=
            '$moduleMode|$moduleFilter|$stateFilter|$groupByState|${opts.showContext}|${opts.showInferred}') {
      _compute();
    }
    final layout = _layout!;
    final cs = Theme.of(context).colorScheme;
    final groups = groupByState && !moduleMode ? _states : _modules;
    final groupIndex = {for (final (i, m) in groups.indexed) m: i};
    Color colorOf(GraphNode n) => Palette.of(
      groupIndex[moduleMode
              ? n.module
              : (groupByState ? n.statePath : n.module)] ??
          0,
    );

    final adjacency = <String, Set<String>>{};
    for (final e in _edges) {
      adjacency.putIfAbsent(e.source, () => {}).add(e.target);
      adjacency.putIfAbsent(e.target, () => {}).add(e.source);
    }
    final sel = selected == null
        ? null
        : _nodes.where((n) => n.id == selected).firstOrNull;
    final dependsOn = sel == null
        ? <String>[]
        : [
            for (final e in _edges)
              if (e.source == sel.id) e.target,
          ];
    final usedBy = sel == null
        ? <String>[]
        : [
            for (final e in _edges)
              if (e.target == sel.id) e.source,
          ];

    return Column(
      children: [
        _toolbar(context),
        _skipped(context),
        if (_nodes.isEmpty)
          Expanded(
            child: Center(
              child: Column(
                mainAxisSize: MainAxisSize.min,
                children: [
                  Text(context.s.graphOnlyContext),
                  const SizedBox(height: 8),
                  FilledButton(
                    onPressed: () => _setOpts(opts.copyWith(showContext: true)),
                    child: Text(context.s.graphShowContext),
                  ),
                ],
              ),
            ),
          )
        else
          Expanded(
            child: Card(
              clipBehavior: Clip.antiAlias,
              child: Row(
                children: [
                  Expanded(
                    child: LayoutBuilder(
                      builder: (context, c) {
                        if (_fitKey != _key) {
                          _fitKey = _key;
                          final scale = math.min(
                            math.min(
                              c.maxWidth / layout.size.width,
                              c.maxHeight / layout.size.height,
                            ),
                            1.4,
                          );
                          final dx =
                              (c.maxWidth - layout.size.width * scale) / 2;
                          final dy =
                              (c.maxHeight - layout.size.height * scale) / 2;
                          _tc.value = Matrix4.identity()
                            ..translateByDouble(dx, dy, 0, 1)
                            ..scaleByDouble(scale, scale, 1, 1);
                        }
                        String? nodeAt(Offset local) {
                          final p = _tc.toScene(local);
                          String? hit;
                          var best = 18.0;
                          for (final n in _nodes) {
                            final o = layout.positions[n.id]!;
                            final dist = (o - p).distance;
                            if (dist < best) {
                              best = dist;
                              hit = n.id;
                            }
                          }
                          return hit;
                        }

                        return MouseRegion(
                          onHover: (e) {
                            final id = nodeAt(e.localPosition);
                            _hoverAt = e.localPosition;
                            if (id != _hovered) setState(() => _hovered = id);
                          },
                          onExit: (_) => setState(() => _hovered = null),
                          child: Stack(
                            children: [
                              Positioned.fill(
                                child: GestureDetector(
                                  onTapUp: (d) => setState(
                                    () => selected = nodeAt(d.localPosition),
                                  ),
                                  child: InteractiveViewer(
                                    transformationController: _tc,
                                    constrained: false,
                                    minScale: 0.15,
                                    maxScale: 4,
                                    boundaryMargin: const EdgeInsets.all(400),
                                    child: SizedBox(
                                      width: layout.size.width,
                                      height: layout.size.height,
                                      child: CustomPaint(
                                        painter: _GraphPainter(
                                          nodes: _nodes,
                                          edges: _edges,
                                          layout: layout,
                                          colorOf: colorOf,
                                          selected: selected,
                                          neighbors: selected == null
                                              ? const {}
                                              : (adjacency[selected] ??
                                                    const {}),
                                          query: query,
                                          labelAll: _nodes.length <= 60,
                                          textColor: Theme.of(context)
                                              .colorScheme
                                              .onSurface,
                                          edgeColor: cs.outline,
                                          crossColor: cs.tertiary,
                                        ),
                                      ),
                                    ),
                                  ),
                                ),
                              ),
                              if (_hovered != null)
                                Positioned(
                                  left: _hoverAt.dx + 12,
                                  top: _hoverAt.dy + 12,
                                  child: IgnorePointer(
                                    child: Material(
                                      elevation: 2,
                                      borderRadius: BorderRadius.circular(6),
                                      color: cs.inverseSurface,
                                      child: Padding(
                                        padding: const EdgeInsets.symmetric(
                                          horizontal: 8,
                                          vertical: 4,
                                        ),
                                        child: Text(
                                          _hovered!.replaceFirst('::', ' › '),
                                          style: TextStyle(
                                            fontSize: 12,
                                            color: cs.onInverseSurface,
                                          ),
                                        ),
                                      ),
                                    ),
                                  ),
                                ),
                            ],
                          ),
                        );
                      },
                    ),
                  ),
                  if (sel != null)
                    SizedBox(
                      width: 280,
                      child: _NodePanel(
                        node: sel,
                        dependsOn: dependsOn,
                        usedBy: usedBy,
                        onSelect: (id) => setState(() => selected = id),
                      ),
                    ),
                ],
              ),
            ),
          ),
        const SizedBox(height: 6),
        if (_drawn('inferred') || _drawn('cross_state')) _legend(context, cs),
        Wrap(
          spacing: 10,
          children: [
            for (final m in groups.take(8))
              Row(
                mainAxisSize: MainAxisSize.min,
                children: [
                  Container(
                    width: 10,
                    height: 10,
                    decoration: BoxDecoration(
                      color: Palette.of(groupIndex[m]!),
                      shape: BoxShape.circle,
                    ),
                  ),
                  const SizedBox(width: 4),
                  Text(m, style: const TextStyle(fontSize: 11)),
                ],
              ),
          ],
        ),
      ],
    );
  }
}

class _NodePanel extends StatelessWidget {
  const _NodePanel({
    required this.node,
    required this.dependsOn,
    required this.usedBy,
    required this.onSelect,
  });
  final GraphNode node;
  final List<String> dependsOn;
  final List<String> usedBy;
  final void Function(String id) onSelect;

  @override
  Widget build(BuildContext context) {
    final t = Theme.of(context).textTheme;
    Widget list(String title, List<String> ids) => Column(
      crossAxisAlignment: CrossAxisAlignment.start,
      children: [
        const SizedBox(height: 12),
        Text('$title (${ids.length})', style: t.labelLarge),
        for (final id in ids.take(30))
          InkWell(
            onTap: () => onSelect(id),
            child: Padding(
              padding: const EdgeInsets.symmetric(vertical: 2),
              child: Text(
                id.replaceFirst('::', ' › '),
                style: const TextStyle(fontSize: 11),
              ),
            ),
          ),
      ],
    );
    return Container(
      decoration: BoxDecoration(
        border: Border(left: BorderSide(color: Theme.of(context).dividerColor)),
      ),
      padding: const EdgeInsets.all(12),
      child: SingleChildScrollView(
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            SelectableText(shortId(node.id), style: t.titleSmall),
            const SizedBox(height: 6),
            Wrap(
              spacing: 6,
              children: [
                Tag(node.kind),
                if (node.type.isNotEmpty) Tag(node.type),
                Tag(node.module),
                if (node.statePath.isNotEmpty)
                  Tag(node.statePath, icon: Icons.account_tree_outlined),
                if (node.instances > 1)
                  Tag(context.s.instancesTag(node.instances)),
              ],
            ),
            list(context.s.dependsOnTitle, dependsOn),
            list(context.s.usedByTitle, usedBy),
          ],
        ),
      ),
    );
  }
}

class _GraphPainter extends CustomPainter {
  _GraphPainter({
    required this.nodes,
    required this.edges,
    required this.layout,
    required this.colorOf,
    required this.selected,
    required this.neighbors,
    required this.query,
    required this.labelAll,
    required this.textColor,
    required this.edgeColor,
    required this.crossColor,
  });

  final List<GraphNode> nodes;
  final List<GraphEdge> edges;
  final GraphLayout layout;
  final Color Function(GraphNode) colorOf;
  final String? selected;
  final Set<String> neighbors;
  final String query;
  final bool labelAll;
  final Color textColor;
  final Color edgeColor;
  final Color crossColor;

  @override
  void paint(Canvas canvas, Size size) {
    final hasSel = selected != null;
    for (final e in edges) {
      final a = layout.positions[e.source];
      final b = layout.positions[e.target];
      if (a == null || b == null) continue;
      final active = hasSel && (e.source == selected || e.target == selected);
      final base = e.kind == 'cross_state' ? crossColor : edgeColor;
      final paint = Paint()
        ..color = active
            ? textColor.withValues(alpha: 0.85)
            : base.withValues(
                alpha: hasSel ? 0.12 : (e.kind == 'cross_state' ? 0.8 : 0.35),
              )
        ..strokeWidth = active ? 1.8 : 1;
      drawEdgeLine(canvas, a, b, paint, e.kind);
      // arrow towards the target (the dependency)
      final dir = (b - a);
      final len = dir.distance;
      if (len > 24) {
        final u = dir / len;
        final tip = b - u * 11;
        final left = Offset(-u.dy, u.dx) * 3.5;
        canvas.drawPath(
          Path()
            ..moveTo(tip.dx, tip.dy)
            ..lineTo(tip.dx - u.dx * 7 + left.dx, tip.dy - u.dy * 7 + left.dy)
            ..lineTo(tip.dx - u.dx * 7 - left.dx, tip.dy - u.dy * 7 - left.dy)
            ..close(),
          paint..style = PaintingStyle.fill,
        );
      }
    }
    for (final n in nodes) {
      final o = layout.positions[n.id]!;
      final dim =
          (hasSel && n.id != selected && !neighbors.contains(n.id)) ||
          (query.isNotEmpty && !shortId(n.id).toLowerCase().contains(query));
      final r =
          math.min(14.0, 6.0 + math.sqrt(n.instances.toDouble()) * 2) +
          (n.kind == 'module' ? 3 : 0);
      final c = colorOf(n);
      final fill = Paint()..color = c.withValues(alpha: dim ? 0.18 : 0.95);
      if (n.kind == 'data') {
        canvas.drawRect(
          Rect.fromCenter(center: o, width: r * 1.7, height: r * 1.7),
          fill,
        );
      } else {
        canvas.drawCircle(o, r, fill);
      }
      if (n.id == selected) {
        canvas.drawCircle(
          o,
          r + 4,
          Paint()
            ..color = textColor
            ..style = PaintingStyle.stroke
            ..strokeWidth = 2,
        );
      }
      final showLabel =
          !dim &&
          (labelAll ||
              n.id == selected ||
              neighbors.contains(n.id) ||
              (query.isNotEmpty));
      if (showLabel) {
        final label = n.kind == 'module'
            ? shortId(n.id)
            : (n.type.isEmpty ? shortId(n.id) : '${n.type}.${n.name}');
        final tp = TextPainter(
          text: TextSpan(
            text: label,
            style: TextStyle(fontSize: 10.5, color: textColor),
          ),
          textDirection: TextDirection.ltr,
          maxLines: 1,
          ellipsis: '…',
        )..layout(maxWidth: 140);
        tp.paint(canvas, o + Offset(-tp.width / 2, r + 3));
      }
    }
  }

  @override
  bool shouldRepaint(_GraphPainter old) =>
      old.selected != selected ||
      old.query != query ||
      old.nodes != nodes ||
      old.edges != edges ||
      old.layout != layout;
}

/// Solid for declared edges, short dashes for inferred ones and long dashes for edges between states.
void drawEdgeLine(Canvas canvas, Offset a, Offset b, Paint paint, String kind) {
  final (on, off) = switch (kind) {
    'inferred' => (4.0, 4.0),
    'cross_state' => (10.0, 5.0),
    _ => (0.0, 0.0),
  };
  final len = (b - a).distance;
  if (on == 0 || len == 0) {
    canvas.drawLine(a, b, paint);
    return;
  }
  final u = (b - a) / len;
  for (var d = 0.0; d < len; d += on + off) {
    canvas.drawLine(a + u * d, a + u * math.min(d + on, len), paint);
  }
}

class _EdgeSamplePainter extends CustomPainter {
  _EdgeSamplePainter(this.kind, this.color);
  final String kind;
  final Color color;

  @override
  void paint(Canvas canvas, Size size) => drawEdgeLine(
    canvas,
    Offset(0, size.height / 2),
    Offset(size.width, size.height / 2),
    Paint()
      ..color = color
      ..strokeWidth = 1.6,
    kind,
  );

  @override
  bool shouldRepaint(_EdgeSamplePainter old) =>
      old.kind != kind || old.color != color;
}
