from terraformation.graph import build_graph, build_project_graph
from terraformation_core.diff import count_changes, diff_states
from terraformation_core.masking import MASK
from terraformation_core.models import Instance, ParsedState, StateInfo
from terraformation_core.parser import parse_state


def _states(fixture_bytes):
    return (
        parse_state(fixture_bytes("tf-1.5.7-serial8.tfstate")),
        parse_state(fixture_bytes("tf-1.5.7-serial9.tfstate")),
    )


def test_diff(fixture_bytes):
    a, b = _states(fixture_bytes)
    d = diff_states(a, b, StateInfo(version_id="v8"), StateInfo(version_id="v9"))
    assert [r.address for r in d.added] == ["aws_sns_topic.alerts"]
    assert [r.address for r in d.removed] == ['module.net.aws_subnet.s["b"]']
    mods = {m.address: m for m in d.modified}
    assert set(mods) == {"aws_s3_bucket.logs", "aws_iam_access_key.ci"}
    bucket = mods["aws_s3_bucket.logs"]
    kinds = {(c.key, c.kind) for c in bucket.changes}
    assert ("tags.team", "changed") in kinds and ("tags.cost", "added") in kinds
    assert "-" in bucket.unified_diff and "+" in bucket.unified_diff
    assert mods["aws_iam_access_key.ci"].sensitive_changed
    assert not mods["aws_iam_access_key.ci"].changes
    assert d.summary.added == 1 and d.summary.removed == 1 and d.summary.modified == 2
    assert d.summary.unchanged == 2
    assert [o.name for o in d.outputs] == ["bucket"]
    assert d.from_.version_id == "v8" and d.to.serial == 9
    assert "zzzz" not in d.model_dump_json()


def test_diff_identical_has_no_changes(fixture_bytes):
    a, _ = _states(fixture_bytes)
    d = diff_states(a, a)
    assert d.summary.modified == 0 and not d.added and not d.removed and not d.outputs


def test_count_changes(fixture_bytes):
    a, b = _states(fixture_bytes)
    assert count_changes(None, a) == (len(a.instances), 0, 0)
    assert count_changes(a, b) == (1, 1, 2)


def test_graph(fixture_bytes):
    a, _ = _states(fixture_bytes)
    g = build_graph(a)
    ids = {n.id for n in g.nodes}
    assert "module.net.aws_subnet.s" in ids and "module.net" in ids
    sub = next(n for n in g.nodes if n.id == "module.net.aws_subnet.s")
    assert sub.instances == 2
    edges = {(e.source, e.target) for e in g.edges}
    assert ("aws_iam_access_key.ci", "aws_s3_bucket.logs") in edges
    assert ("aws_s3_bucket.logs", "module.net") in edges
    assert ("module.net.aws_subnet.s", "module.net.aws_vpc.v") in edges
    me = {(e.source, e.target): e.count for e in g.module_edges}
    assert me[("root", "module.net")] == 1


# ---- inferred edges and context nodes ------------------------------------------------------
def _inst(address, type_, attrs, deps=(), mode="managed"):
    return Instance(
        address=address,
        base_address=address,
        type=type_,
        name=address.rsplit(".", 1)[-1],
        mode=mode,
        provider='provider["registry.terraform.io/hashicorp/aws"]',
        attributes=attrs,
        dependencies=list(deps),
    )


FN_ARN = "arn:aws:lambda:us-east-2:123456789012:function:fn"
TOPIC_ARN = "arn:aws:sns:us-east-2:123456789012:t"


def _state(*instances):
    return ParsedState(instances=list(instances))


def test_inferred_edges_follow_exact_arns_only():
    state = _state(
        _inst("aws_sns_topic.t", "aws_sns_topic", {"arn": TOPIC_ARN, "id": TOPIC_ARN, "name": "t"}),
        _inst("aws_lambda_function.fn", "aws_lambda_function", {"arn": FN_ARN, "function_name": "fn"}),
        _inst(
            "aws_lambda_permission.p",
            "aws_lambda_permission",
            {"function_name": "fn", "source_arn": TOPIC_ARN},
        ),
        _inst("aws_cloudwatch_metric_alarm.a", "aws_cloudwatch_metric_alarm", {"alarm_actions.0": TOPIC_ARN}),
        _inst(
            "aws_sqs_queue.q", "aws_sqs_queue", {"name": "t", "tags.topic": MASK, "tags.n": "arn:aws:sns:x"}
        ),
    )
    g = build_graph(state)
    # the masked value, the own identity, the name-only and the truncated ARN draw nothing
    assert [(e.source, e.target, e.kind) for e in g.edges] == [
        ("aws_cloudwatch_metric_alarm.a", "aws_sns_topic.t", "inferred"),
        ("aws_lambda_permission.p", "aws_sns_topic.t", "inferred"),
    ]


def test_declared_edge_wins_and_context_nodes_are_flagged():
    state = _state(
        _inst("aws_sns_topic.t", "aws_sns_topic", {"arn": TOPIC_ARN, "id": TOPIC_ARN}),
        _inst(
            "aws_cloudwatch_metric_alarm.a",
            "aws_cloudwatch_metric_alarm",
            {"x.0": TOPIC_ARN},
            ["aws_sns_topic.t"],
        ),
        _inst("data.aws_region.current", "aws_region", {}, mode="data"),
    )
    g = build_graph(state)
    assert [e.kind for e in g.edges] == ["declared"]
    assert {n.id: n.context for n in g.nodes} == {
        "aws_sns_topic.t": False,
        "aws_cloudwatch_metric_alarm.a": False,
        "data.aws_region.current": True,
    }


def test_project_graph_links_lambda_reference_across_states():
    edge = _state(
        _inst("aws_lambda_permission.p", "aws_lambda_permission", {"function_name": f"{FN_ARN}:live"})
    )
    svc = _state(
        _inst("aws_lambda_function.fn", "aws_lambda_function", {"arn": FN_ARN, "function_name": "fn"})
    )
    g = build_project_graph([("edge", edge), ("svc", svc)])
    assert [(e.source, e.target, e.kind) for e in g.edges] == [
        ("edge::aws_lambda_permission.p", "svc::aws_lambda_function.fn", "cross_state")
    ]
    assert {n.state_path for n in g.nodes} == {"edge", "svc"}


def test_a_hidden_value_draws_no_edge():
    aws = 'provider["registry.terraform.io/hashicorp/aws"]'
    resources = [
        {"type": rtype, "name": "n", "provider": aws, "instances": [{"attributes": attributes}]}
        for rtype, attributes in (
            ("aws_sns_topic", {"arn": TOPIC_ARN}),
            ("aws_sqs_queue", {"topic": TOPIC_ARN}),  # the visible copy draws the only edge
            ("kubernetes_secret", {"data": {"a": TOPIC_ARN}}),
        )
    ]
    edges = build_graph(parse_state({"version": 4, "resources": resources})).edges
    assert [e.source for e in edges] == ["aws_sqs_queue.n"]
