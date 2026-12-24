"""Validation of a plugin's picture sources."""
import pytest

import plugin_store

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("manifest", [{}, {"casa": None}, {"casa": []}, {"casa": {}}])
def test_picture_hosts_absent(manifest):
    assert plugin_store.manifest_picture_hosts(manifest) == ()


@pytest.mark.parametrize("hosts", [
    ["a.b"],
    ["z-1.cdn.example", "a.example"],
    ["123.a45"],
    ["a--b.example"],
    [f"{i}.example" for i in range(8)],
    ["a" * 63 + ".example"],
    [".".join(["a" * 63] * 3 + ["b" * 61])],
])
def test_picture_hosts_in_declared_order(hosts):
    assert plugin_store.manifest_picture_hosts({"casa": {"pictureHosts": hosts}}) == tuple(hosts)


@pytest.mark.parametrize("hosts", [
    None, False, 1, {}, "a.example", ("a.example",), [],
    [f"{i}.example" for i in range(9)],
    ["a.example", None], [1], [[]], [""], ["localhost"],
    [".a.example"], ["a..example"], ["a.example."],
    ["-a.example"], ["a-.example"], ["a.-b.example"], ["a.example-"],
    ["a" * 64 + ".example"],
    [".".join(["a" * 63] * 3 + ["b" * 62])],
    ["a.123"], ["127.0.0.1"], ["127.0.0.0x1"], ["123.4a5"], ["a.example", "a.example"],
    ["*.example"], ["https://a.example"], ["a.example:443"], ["a.example/path"],
    ["A.example"], [" a.example"], ["a.example "], ["a. exam"], ["a.example\n"],
    ["a_b.example"], ["café.example"], ["a.١b"], ["a.example?x"], ["user" + "@" + "a.example"],
])
def test_invalid_picture_hosts(hosts):
    with pytest.raises(plugin_store.StoreError, match=r"^casa\.pictureHosts: .+") as exc:
        plugin_store.manifest_picture_hosts({"casa": {"pictureHosts": hosts}})
    assert exc.value.reason_code == "picture_hosts_invalid"
