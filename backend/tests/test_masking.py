"""Secrets of Google states (spec 002, Requirement 10). Made-up values are built at run time."""

import base64
import json

import pytest

from terraformation_core.diff import diff_states
from terraformation_core.masking import MASK
from terraformation_core.parser import parse_state

FAKE = "Zz9" * 20
PEM = "-----BEGIN " + "PRIVATE KEY-----\n" + FAKE
KEY_FILE = json.dumps({"type": "service_account", "private_key": PEM}, indent=2)
ENCODED = base64.b64encode(KEY_FILE.encode()).decode()
COMPACT = base64.b64encode(json.dumps({"private_key": PEM}).encode()).decode()
PASS = "pass" + "word="
LINK = "https://storage.googleapis.com/b/o?"


def _state(attrs, rtype="google_thing", output=None):
    res = {"type": rtype, "name": "x", "instances": [{"attributes": attrs}]}
    outputs = {} if output is None else {"o": {"value": output, "type": "string"}}
    return parse_state({"version": 4, "resources": [res], "outputs": outputs})


@pytest.mark.parametrize(
    "value",
    [
        KEY_FILE,
        ENCODED,
        COMPACT,
        "\n".join(ENCODED[i : i + 76] for i in range(0, len(ENCODED), 76)),
        "export CREDS=" + ENCODED,
        "AI" + "za" + FAKE[:35],
        "GOC" + "SPX-" + FAKE[:28],
        "ya" + "29." + "c." + FAKE,
        "Server=db;User Id=app;" + "Pass" + "word=" + FAKE,
        "host=10.0.0.1 dbname=app " + PASS + FAKE,
        "Server=db;" + "Pw" + "d={" + FAKE + "}",
        "jdbc:postgresql://db/app?user=app&" + PASS + FAKE,
        "jdbc:sqlserver://app:" + FAKE + "@db",
        "jdbc:oracle:thin:app/" + FAKE + "@//db:1521/x",
        LINK + "X-Goog-Algorithm=GOOG4&X-Goog-Signature=" + "ab12" * 16,
        LINK + "GoogleAccessId=app&Expires=1&Signature=" + FAKE,
        # escaped signed links
        '{"u":"' + LINK + "a=1\\u0026X-Goog-Signature=" + "ab12" * 16 + '"}',
        LINK + "a=1&amp;X-Goog-Signature=" + "ab12" * 16,
        "u=" + LINK.replace("?", "%3F") + "X-Goog-Signature%3D" + "ab12" * 16,
        # encoded keys split and wrapped
        "run:\n  cat <<EOF\n" + "\n".join("    " + ENCODED[i : i + 64] for i in range(0, len(ENCODED), 64)),
        "KEY=\\n".join(["", ENCODED[:30]]) + "\\n" + ENCODED[30:],
        base64.b64encode(("\n [" + KEY_FILE + "]").encode()).decode(),
        base64.urlsafe_b64encode(PEM.encode() + b"\xfb\xef" * 40).decode(),
        # passwords in addresses
        "postgresql+psycopg2://app:" + FAKE + "@db/app",
        "sqlserver://app:" + FAKE + "@db",
        "https:\\/\\/app:" + FAKE + "@host",
        "app:" + FAKE + "@tcp(db:3306)/app",
        "app:p@" + FAKE + "@unix(/tmp/s)/app",
        "app:" + FAKE + "@/app",
        PASS + "$" + FAKE,
        PASS + "${DB_PASS:-" + FAKE + "}",
        PASS + "$(echo " + FAKE + ")",
        PASS + '{{ default "' + FAKE + '" .x }}',
        "key=a_AI" + "za" + FAKE[:35],
        "Server=x;\nPw" + "d=" + FAKE,
        PASS + "=" + FAKE,
        PASS + "$SUMMER2024",
        PASS + "${abc}",
        PASS + "$(/bin/echo " + FAKE + ")",
        PASS + "{{" + FAKE + "}}",
    ],
)
def test_secret_value_forms_are_masked_everywhere(value):
    state = _state({"signed_url": value}, output=value)
    assert state.instances[0].attributes["signed_url"] == MASK
    assert state.outputs[0].value == MASK


@pytest.mark.parametrize(
    "value",
    [
        base64.b64encode(json.dumps({"kind": "public", "note": FAKE * 3}).encode()).decode(),
        LINK + "alt=media",
        "#!/bin/sh\nPWD=/srv/app\ncd $PWD",
        "if " + PASS + "= other",
        "jdbc:postgresql://db:5432/app",
        "http://host:8080/path?mail=a@example.com",
        "git@github.com:org/repo.git",
        PASS + "$DB_PASS",
        "export PG" + PASS.upper() + '"${DB_PASS}"; psql',
        PASS + "%DB_PASS%;Server=db",
        PASS + "{{resolve:secretsmanager:name}}",
        PASS + "$(aws ssm get-parameter --name /db) psql",
    ],
)
def test_useful_values_stay_visible(value):
    assert _state({"description": value}).instances[0].attributes["description"] == value


@pytest.mark.parametrize(
    ("rtype", "attrs", "key"),
    [
        ("kubernetes_secret", {"data": {"a.txt": FAKE}}, "data.a.txt"),
        ("kubernetes_secret_v1", {"binary_data": {"a": FAKE}}, "binary_data.a"),
        ("kubernetes_secret_v1_data", {"data": {"a": FAKE}}, "data.a"),
        (
            "kubernetes_secret",
            {"metadata": [{"annotations": {"kubectl.kubernetes.io/last-applied-configuration": FAKE}}]},
            "metadata.0.annotations.kubectl.kubernetes.io/last-applied-configuration",
        ),
        (
            "kubernetes_manifest",
            {"manifest": {"value": {"kind": "Secret", "stringData": {"a": FAKE}}}},
            "manifest.value.stringData.a",
        ),
        ("google_container_cluster", {"master_auth": [{"client_key": FAKE}]}, "master_auth.0.client_key"),
        ("google_apikeys_key", {"key_string": FAKE}, "key_string"),
    ],
)
def test_unmarked_secrets_are_masked_by_resource_type_or_name(rtype, attrs, key):
    state = _state(attrs, rtype)
    assert state.instances[0].attributes[key] == MASK
    assert FAKE not in state.model_dump_json()


def test_flat_attributes_of_a_kubernetes_secret_are_masked():
    res = {
        "type": "kubernetes_secret",
        "name": "x",
        "instances": [{"attributes_flat": {"data.%": "1", "data.a": FAKE}}],
    }
    attrs = parse_state({"version": 4, "resources": [res]}).instances[0].attributes
    assert attrs == {"data.%": "1", "data.a": MASK}


def test_only_secret_manifests_and_private_keys_are_masked():
    config = {"manifest": {"value": {"kind": "ConfigMap", "data": {"a": "info"}}}}
    assert _state(config, "kubernetes_manifest").instances[0].attributes["manifest.value.data.a"] == "info"
    auth = {"master_auth": [{"client_certificate": "public"}]}
    assert _state(auth).instances[0].attributes["master_auth.0.client_certificate"] == "public"


def test_changed_masked_value_is_reported_without_the_value():
    old, new = (_state({"data": {"a": v}}, "kubernetes_secret") for v in (FAKE + "old", FAKE + "new"))
    result = diff_states(old, new)
    assert result.modified[0].sensitive_changed
    assert FAKE not in result.model_dump_json()


def test_changed_hidden_output_is_reported_without_the_value():
    old, new = (_state({}, output=PASS + FAKE + v) for v in ("old", "new"))
    changes = diff_states(old, new).outputs
    assert [(c.kind, c.old, c.new) for c in changes] == [("changed", MASK, MASK)]


def test_hidden_change_is_marked_next_to_a_visible_one():
    old, new = (_state({"size": v, "password": FAKE + v}) for v in ("1", "2"))
    assert diff_states(old, new).modified[0].sensitive_changed


@pytest.mark.parametrize(
    ("rtype", "attrs", "key"),
    [
        (
            "kubernetes_manifest",
            {"manifest": json.dumps({"kind": "Secret", "data": {"a": FAKE}})},
            "manifest",
        ),
        ("kubectl_manifest", {"yaml_body": "apiVersion: v1\nkind: Secret\ndata:\n  a: " + FAKE}, "yaml_body"),
        (
            "kubernetes_resources",
            {"objects": {"kind": "SecretList", "items": [{"data": {"a": FAKE}}]}},
            "objects.items.0.data.a",
        ),
    ],
)
def test_kubernetes_secrets_as_text_or_list_are_masked(rtype, attrs, key):
    assert _state(attrs, rtype).instances[0].attributes[key] == MASK


def test_hidden_change_past_the_cut_of_a_long_output_is_reported():
    old, new = (_state({}, output={"a": "x" * 5000, "password": FAKE + v}) for v in ("old", "new"))
    assert [c.kind for c in diff_states(old, new).outputs] == ["changed"]
