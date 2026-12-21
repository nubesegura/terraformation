import 'package:material_ui/material_ui.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:flutter_riverpod/misc.dart' show Override;
import 'package:flutter_test/flutter_test.dart';
import 'package:go_router/go_router.dart';
import 'package:terraformation_web/core/api/models.dart';
import 'package:terraformation_web/core/providers.dart';
import 'package:terraformation_web/features/aws/aws_resources_tab.dart';
import 'package:terraformation_web/features/dashboard/dashboard_page.dart';
import 'package:terraformation_web/features/graph/graph_view.dart';
import 'package:terraformation_web/l10n/app_strings.dart';
import 'package:terraformation_web/shared/widgets.dart';

Widget wrap(Widget w, {AppLang lang = AppLang.en}) => MaterialApp(
      home: AppStringsScope(
        strings: AppStrings(lang),
        child: Scaffold(body: Center(child: w)),
      ),
    );

void main() {
  testWidgets('LockBadge tells locked, released and no locking detected apart', (t) async {
    await t.pumpWidget(wrap(const LockBadge(lock: LockInfo(status: 'locked', who: 'ana'))));
    expect(find.text('Locked'), findsOneWidget);
    await t.pumpWidget(wrap(const LockBadge(lock: LockInfo(status: 'locked', alert: true))));
    expect(find.text('Locked (alert)'), findsOneWidget);
    await t.pumpWidget(wrap(const LockBadge(lock: LockInfo(status: 'released'))));
    expect(find.text('Released'), findsOneWidget);
    await t.pumpWidget(wrap(const LockBadge(lock: LockInfo(status: 'none_detected'))));
    expect(find.text('No locking detected'), findsOneWidget);
  });

  testWidgets('LockBadge is shown in Spanish when the language is Spanish', (t) async {
    await t.pumpWidget(wrap(const LockBadge(lock: LockInfo(status: 'released')), lang: AppLang.es));
    expect(find.text('Liberado'), findsOneWidget);
    expect(find.text('Released'), findsNothing);
  });

  testWidgets('ChangeCounts shows +/−/~', (t) async {
    await t.pumpWidget(wrap(const ChangeCounts(added: 2, removed: 1, modified: 3)));
    expect(find.text('+2'), findsOneWidget);
    expect(find.text('−1'), findsOneWidget);
    expect(find.text('~3'), findsOneWidget);
  });

  testWidgets('AsyncView shows the error with a retry button', (t) async {
    var retried = false;
    await t.pumpWidget(wrap(AsyncView<int>(
      value: AsyncValue<int>.error('boom', StackTrace.empty),
      builder: (_) => const Text('ok'),
      onRetry: () => retried = true,
    )));
    expect(find.text('boom'), findsOneWidget);
    await t.tap(find.text('Retry'));
    expect(retried, isTrue);
  });

  Widget graphApp(Widget w, {List<Override> overrides = const []}) => ProviderScope(
        overrides: overrides,
        child: MaterialApp(
          home: AppStringsScope(
            strings: const AppStrings(AppLang.en),
            child: Scaffold(body: SizedBox(width: 1100, height: 700, child: w)),
          ),
        ),
      );

  const ctx = GraphNode(id: 'data.aws_region.current', kind: 'data', type: 'aws_region', name: 'current', context: true);
  const res = GraphNode(id: 'aws_s3_bucket.b', kind: 'resource', type: 'aws_s3_bucket', name: 'b');
  const res2 = GraphNode(id: 'aws_s3_bucket.c', kind: 'resource', type: 'aws_s3_bucket', name: 'c');

  testWidgets('graph hides context data sources by default, toggles them and shows the legend', (t) async {
    const g = DependencyGraph(
      nodes: [ctx, res, res2],
      edges: [GraphEdge(source: 'aws_s3_bucket.b', target: 'aws_s3_bucket.c', kind: 'inferred')],
      moduleEdges: [],
    );
    await t.pumpWidget(graphApp(const DependencyGraphView(graph: g)));
    expect(find.text('2 nodes · 1 dependencies'), findsOneWidget);
    expect(find.textContaining('1 hidden'), findsOneWidget);
    expect(find.text('Inferred (matched by ARN)'), findsOneWidget);
    await t.tap(find.textContaining('Context data sources'));
    await t.pump();
    expect(find.text('3 nodes · 1 dependencies'), findsOneWidget);
    await t.tap(find.text('Inferred dependencies'));
    await t.pump();
    expect(find.text('3 nodes · 0 dependencies'), findsOneWidget);
  });

  testWidgets('graph with only context nodes offers to show them', (t) async {
    const g = DependencyGraph(nodes: [ctx], edges: [], moduleEdges: []);
    await t.pumpWidget(graphApp(const DependencyGraphView(graph: g)));
    await t.tap(find.text('Show context data sources'));
    await t.pump();
    expect(find.text('1 nodes · 0 dependencies'), findsOneWidget);
  });

  testWidgets('graph truncates at 600 nodes', (t) async {
    final g = DependencyGraph(
      nodes: [for (var i = 0; i < 601; i++) GraphNode(id: 'n$i', kind: 'resource')],
      edges: const [],
      moduleEdges: const [],
    );
    await t.pumpWidget(graphApp(DependencyGraphView(graph: g)));
    expect(find.text('showing the first 600; filter by module'), findsOneWidget);
  });

  testWidgets('whole project switch loads the project graph and names skipped states', (t) async {
    const stateRef = (project: 'p', workspace: 'default', path: 'a/terraform.tfstate');
    const pg = ProjectGraph(
      graph: DependencyGraph(
        nodes: [GraphNode(id: 'a::x.y', kind: 'resource', type: 'x', name: 'y', statePath: 'a')],
        edges: [],
        moduleEdges: [],
      ),
      statesTotal: 3,
      statesIncluded: 2,
      statesSkipped: [SkippedState(path: 'big/terraform.tfstate', reason: 'time_budget')],
    );
    await t.pumpWidget(graphApp(
      const GraphTab(stateRef: stateRef, version: 'v1'),
      overrides: [
        graphProvider.overrideWith((ref, k) => const DependencyGraph(nodes: [res], edges: [], moduleEdges: [])),
        projectGraphProvider.overrideWith((ref, k) => pg),
      ],
    ));
    await t.pumpAndSettle();
    await t.tap(find.text('Whole project'));
    await t.pumpAndSettle();
    expect(find.text('Showing 2 of 3 states'), findsOneWidget);
    expect(find.text('big/terraform.tfstate · time limit reached'), findsOneWidget);
  });

  AwsResources aws(List<AwsLinked> linked) => AwsResources(
        map: const AwsMapStatus(state: 'ok', stale: false, staleAfterDays: 90, entries: 1),
        coverage: AwsCoverage(
            managedTotal: 1, mapped: 0, linked: linked.length, unmapped: 0, percent: 100, awsResources: 0, unmappedByReason: const {}),
        resources: const [],
        unmapped: const [],
        helpers: const [],
        data: const [],
        linked: linked,
      );

  testWidgets('linked section is shown with its counter, opens the other state, and is hidden when empty', (t) async {
    const stateRef = (project: 'p', workspace: 'default', path: 'terraform.tfstate');
    const link = AwsLinked(
        address: 'aws_lambda_permission.x',
        tfType: 'aws_lambda_permission',
        targetStatePath: 'app/terraform.tfstate',
        targetIdentity: 'fn',
        targetName: 'fn');
    var current = aws([link]);
    final router = GoRouter(routes: [
      GoRoute(path: '/', builder: (_, _) => const Scaffold(body: AwsResourcesTab(stateRef: stateRef))),
      GoRoute(path: '/projects/:p', builder: (_, s) => Text('opened ${s.uri.queryParameters['path']}')),
    ]);
    await t.pumpWidget(ProviderScope(
      overrides: [awsResourcesProvider.overrideWith((ref, k) => current)],
      child: MaterialApp.router(
        routerConfig: router,
        builder: (_, c) => AppStringsScope(strings: const AppStrings(AppLang.en), child: c!),
      ),
    ));
    await t.pumpAndSettle();
    expect(find.text('Linked to another state'), findsOneWidget);
    expect(find.text('Linked'), findsOneWidget);
    await t.tap(find.text('Open state'));
    await t.pumpAndSettle();
    expect(find.text('opened app/terraform.tfstate'), findsOneWidget);
    router.go('/');
    current = aws(const []);
    await t.pumpAndSettle();
    expect(find.text('Linked to another state'), findsNothing);
  });

  testWidgets('BarList with long labels fits a 360 px phone', (t) async {
    t.view.physicalSize = const Size(360, 640);
    t.view.devicePixelRatio = 1;
    addTearDown(t.view.reset);
    await t.pumpWidget(wrap(BarList({'a_very_long_resource_type_name_that_is_cut': 3}, labelWidth: 320)));
    expect(t.takeException(), isNull);
  });
}
