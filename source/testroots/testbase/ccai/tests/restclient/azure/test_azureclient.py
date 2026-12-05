"""
    .. module:: test_azureclient
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: Tests for the Azure Resource Manager client.

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


import json
import unittest.mock

from typing import Any, Dict, List, Optional

from ccai import testbase

from ccai.restclient.azure.azurearmclient import AzureArmClient
from ccai.restclient.azure.azurearmerror import (
    AzureOperationError, AzureOperationTimeout, AzureRequestError,
    ResourceNotFoundError
)
from ccai.restclient.azure.azureobject import (
    AzureObject, normalize_name, resource_name_of
)
from ccai.restclient.azure.azuretokenprovider import (
    AzureTokenError, AzureTokenProvider
)
from ccai.restclient.azure.managementclients import build_management_clients


SUBSCRIPTION = "sub-123"


class FakeResponse:
    """
        Minimal stand-in for a ``requests.Response``.
    """

    def __init__(self, *, status_code: int = 200,
                 payload: Optional[Any] = None, text: Optional[str] = None,
                 reason: str = "OK",
                 headers: Optional[Dict[str, str]] = None) -> None:
        self.status_code = status_code
        self.reason = reason
        self.headers = headers or {}
        if text is not None:
            self.text = text
        elif payload is not None:
            self.text = json.dumps(payload)
        else:
            self.text = ""
        self._payload = payload

    def json(self) -> Any:
        if self._payload is None:
            raise ValueError("no json body")
        return self._payload


class FakeSession:
    """
        Records requests and replays queued responses.
    """

    def __init__(self) -> None:
        self.headers: Dict[str, str] = {}
        self.calls: List[Dict[str, Any]] = []
        self.responses: Dict[str, List[FakeResponse]] = {}
        self.default_response = FakeResponse(payload={})

    def queue(self, *, method: str, match: str,
              response: FakeResponse) -> None:
        key = "{} {}".format(method.upper(), match)
        self.responses.setdefault(key, []).append(response)
        return

    def request(self, method: str, url: str, params=None, data=None,
                headers=None, timeout=None) -> FakeResponse:
        body = None
        if data is not None:
            if isinstance(data, dict) is True:
                # The OAuth2 token endpoint is form-encoded, so `data` is a
                # dict there and requests encodes it; JSON bodies arrive as
                # an already-serialised string.
                body = data
            else:
                body = json.loads(data)

        self.calls.append({"method": method, "url": url,
                           "params": params or {}, "body": body,
                           "headers": headers or {}})

        for key, queued in self.responses.items():
            wanted_method, _, wanted = key.partition(" ")
            if method.upper() == wanted_method and wanted in url:
                if len(queued) > 0:
                    rtnval = queued.pop(0)
                    return rtnval

        rtnval = self.default_response
        return rtnval


class StubTokenProvider:
    """
        A token provider that never performs I/O.
    """

    def token(self, **kwargs: Any) -> str:
        return "stub-token"


def _build_client(session=None):
    """
        Build an ARM client over a fake session.

        :returns: A ``(client, session)`` pair.
    """
    if session is None:
        session = FakeSession()
    client = AzureArmClient(subscription_id=SUBSCRIPTION,
                            token_provider=StubTokenProvider(),
                            session=session, poll_interval=0.0)
    return client, session


# ----------------------------------------------------------------------
# AzureObject
# ----------------------------------------------------------------------

def test_object_reads_top_level_fields():
    obj = AzureObject({"id": "/subs/x", "name": "vnet-a",
                       "location": "eastus"})

    assert obj.name == "vnet-a"
    assert obj.location == "eastus"
    return


def test_object_flattens_properties():
    obj = AzureObject({"name": "vnet-a",
                       "properties": {"addressSpace": {
                           "addressPrefixes": ["10.0.0.0/16"]}}})

    # The SDK's models flattened properties, so consumer code reads
    # vnet.address_space.address_prefixes.
    assert obj.address_space.address_prefixes == ["10.0.0.0/16"]
    return


def test_object_matches_acronym_suffixed_fields():
    obj = AzureObject({"properties": {"diskSizeGB": 128}})

    # A camelCase->snake_case converter would produce disk_size_g_b and never
    # match what consumer code asks for.
    assert obj.disk_size_gb == 128
    return


def test_top_level_wins_over_a_same_named_property():
    obj = AzureObject({"name": "outer",
                       "properties": {"name": "inner"}})

    # A resource's own name must never be shadowed by a property.
    assert obj.name == "outer"
    return


def test_object_reads_absent_field_as_none():
    obj = AzureObject({"name": "vnet-a"})

    assert obj.tags is None
    assert getattr(obj, "address_space", None) is None
    return


def test_object_refuses_private_lookups():
    obj = AzureObject({"name": "x"})

    with testbase.raises(AttributeError):
        getattr(obj, "_ipython_canary")
    return


def test_object_wraps_nested_lists():
    obj = AzureObject({"properties": {"securityRules": [
        {"name": "r1", "properties": {"priority": 100}}]}})

    rules = obj.security_rules
    assert rules[0].name == "r1"
    assert rules[0].priority == 100
    return


def test_myt773_nested_attribute_mutation_is_kept():
    vm = AzureObject({"tags": {"a": "1"},
                      "properties": {"securityRules": []}})

    vm.tags["b"] = "2"
    vm.security_rules.append({"name": "r"})

    # The SDK-era read-modify-write idiom must change the object that is
    # sent back, not a temporary copy.
    assert vm["tags"] == {"a": "1", "b": "2"}
    assert vm["properties"]["securityRules"] == [{"name": "r"}]
    return


def test_myt773_attribute_access_returns_the_stored_object():
    nsg = AzureObject({"properties": {"securityRules": [{"name": "r1"}]}})

    rules = nsg.security_rules
    rule = rules[0]

    # Repeated access hands back the same objects, so a reference taken
    # earlier stays live.
    assert nsg.security_rules is rules
    assert nsg.security_rules[0] is rule
    assert isinstance(rule, AzureObject) is True

    rule.priority = 100
    rules.append({"name": "r2"})

    assert nsg["properties"]["securityRules"][0]["priority"] == 100
    assert nsg.security_rules[1].name == "r2"
    return


def test_normalize_name_is_spelling_insensitive():
    assert normalize_name("disk_size_gb") == normalize_name("diskSizeGB")
    assert normalize_name("address_space") == normalize_name("addressSpace")
    return


def test_resource_name_of_reads_the_trailing_segment():
    resource_id = ("/subscriptions/s/resourceGroups/rg/providers/"
                   "Microsoft.Network/virtualNetworks/vnet-a")

    assert resource_name_of(resource_id) == "vnet-a"
    assert resource_name_of(None) is None
    return


# ----------------------------------------------------------------------
# token provider
# ----------------------------------------------------------------------

def test_service_principal_exchanges_the_secret():
    session = FakeSession()
    session.queue(method="POST", match="/oauth2/v2.0/token",
                  response=FakeResponse(payload={"access_token": "tok-1",
                                                 "expires_in": 3600}))
    provider = AzureTokenProvider(tenant_id="tenant-a", client_id="app-a",
                                  client_secret="secret", session=session)

    assert provider.token(now=1000.0) == "tok-1"
    call = session.calls[0]
    assert "tenant-a" in call["url"]
    return


def test_token_is_cached_until_close_to_expiry():
    session = FakeSession()
    session.queue(method="POST", match="/oauth2/v2.0/token",
                  response=FakeResponse(payload={"access_token": "tok-1",
                                                 "expires_in": 3600}))
    provider = AzureTokenProvider(tenant_id="t", client_id="c",
                                  client_secret="s", session=session)

    provider.token(now=1000.0)
    provider.token(now=1500.0)

    assert len(session.calls) == 1
    return


def test_token_is_refreshed_early():
    session = FakeSession()
    session.queue(method="POST", match="/oauth2/v2.0/token",
                  response=FakeResponse(payload={"access_token": "tok-1",
                                                 "expires_in": 3600}))
    session.queue(method="POST", match="/oauth2/v2.0/token",
                  response=FakeResponse(payload={"access_token": "tok-2",
                                                 "expires_in": 3600}))
    provider = AzureTokenProvider(tenant_id="t", client_id="c",
                                  client_secret="s", session=session)

    provider.token(now=1000.0)
    # 3600s lifetime less the 300s skew expires the cache at 4300.
    second = provider.token(now=4400.0)

    # A token that passes the expiry check and then expires in flight fails
    # the request it was fetched for.
    assert second == "tok-2"
    assert len(session.calls) == 2
    return


def test_managed_identity_asks_the_metadata_service():
    session = FakeSession()
    session.queue(method="GET", match="169.254.169.254",
                  response=FakeResponse(payload={"access_token": "imds-tok",
                                                 "expires_in": 3600}))
    provider = AzureTokenProvider(use_managed_identity=True,
                                  session=session)

    assert provider.token(now=0.0) == "imds-tok"
    assert session.calls[0]["headers"]["Metadata"] == "true"
    return


def test_incomplete_service_principal_is_refused():
    with testbase.raises(AzureTokenError):
        AzureTokenProvider(tenant_id="t", client_id="c",
                           session=FakeSession())
    return


def test_token_failure_surfaces_the_description():
    session = FakeSession()
    session.queue(method="POST", match="/oauth2/v2.0/token",
                  response=FakeResponse(
                      status_code=401, reason="Unauthorized",
                      payload={"error": "invalid_client",
                               "error_description": "secret is expired"}))
    provider = AzureTokenProvider(tenant_id="t", client_id="c",
                                  client_secret="s", session=session)

    with testbase.raises(AzureTokenError) as caught:
        provider.token(now=0.0)

    assert "secret is expired" in str(caught.value)
    return


# ----------------------------------------------------------------------
# transport
# ----------------------------------------------------------------------

def test_request_sends_the_bearer_token_and_api_version():
    client, session = _build_client()

    client.request(method="GET", path="/subscriptions/sub-123/x",
                   api_version="2023-05-01")

    call = session.calls[0]
    assert call["headers"]["Authorization"] == "Bearer stub-token"
    assert call["params"]["api-version"] == "2023-05-01"
    return


def test_404_raises_resource_not_found():
    client, session = _build_client()
    session.queue(method="GET", match="/x",
                  response=FakeResponse(
                      status_code=404, reason="Not Found",
                      payload={"error": {"code": "ResourceGroupNotFound",
                                         "message": "no such group"}}))

    with testbase.raises(ResourceNotFoundError) as caught:
        client.request(method="GET", path="/x", api_version="2023-05-01")

    # Consumer code catches this name to mean "absent, carry on".
    assert caught.value.code == "ResourceGroupNotFound"
    assert caught.value.status_code == 404
    return


def test_other_failures_raise_the_general_error():
    client, session = _build_client()
    session.queue(method="GET", match="/x",
                  response=FakeResponse(
                      status_code=403, reason="Forbidden",
                      payload={"error": {"code": "AuthorizationFailed",
                                         "message": "denied"}}))

    with testbase.raises(AzureRequestError) as caught:
        client.request(method="GET", path="/x", api_version="2023-05-01")

    assert isinstance(caught.value, ResourceNotFoundError) is False
    assert caught.value.code == "AuthorizationFailed"
    return


def test_paginate_follows_next_link():
    client, session = _build_client()
    session.queue(method="GET", match="/things",
                  response=FakeResponse(payload={
                      "value": [{"name": "a"}],
                      "nextLink": "https://management.azure.com/page2"}))
    session.queue(method="GET", match="/page2",
                  response=FakeResponse(payload={"value": [{"name": "b"}]}))

    found = client.paginate(path="/things", api_version="2023-05-01")

    # A truncated listing under-reports owned resources, which on a teardown
    # path means leaked infrastructure.
    assert [entry.name for entry in found] == ["a", "b"]
    return


# ----------------------------------------------------------------------
# long-running operations
# ----------------------------------------------------------------------

def test_synchronous_mutation_is_not_turned_into_a_wait():
    client, session = _build_client()
    session.queue(method="PUT", match="/vnets/a",
                  response=FakeResponse(status_code=200,
                                        payload={"name": "a"}))

    poller = client.begin(method="PUT", path="/vnets/a",
                          api_version="2023-05-01", body={})

    assert poller.done() is True
    assert poller.result(5).name == "a"
    # Only the mutation itself was sent.
    assert len(session.calls) == 1
    return


def test_poller_waits_for_a_succeeded_status():
    client, session = _build_client()
    session.queue(method="PUT", match="/vnets/a",
                  response=FakeResponse(
                      status_code=201, payload={"name": "a"},
                      headers={"Azure-AsyncOperation":
                               "https://management.azure.com/op/1"}))
    session.queue(method="GET", match="/op/1",
                  response=FakeResponse(payload={"status": "InProgress"}))
    session.queue(method="GET", match="/op/1",
                  response=FakeResponse(payload={"status": "Succeeded"}))
    session.queue(method="GET", match="/vnets/a",
                  response=FakeResponse(payload={"name": "a",
                                                 "properties": {"x": 1}}))

    poller = client.begin(method="PUT", path="/vnets/a",
                          api_version="2023-05-01", body={})
    result = poller.result(60)

    assert poller.done() is False
    assert result.name == "a"
    return


def test_poller_raises_on_a_failed_operation():
    client, session = _build_client()
    session.queue(method="PUT", match="/vnets/a",
                  response=FakeResponse(
                      status_code=201, payload={"name": "a"},
                      headers={"Azure-AsyncOperation":
                               "https://management.azure.com/op/2"}))
    session.queue(method="GET", match="/op/2",
                  response=FakeResponse(payload={
                      "status": "Failed",
                      "error": {"code": "QuotaExceeded",
                                "message": "no capacity"}}))

    poller = client.begin(method="PUT", path="/vnets/a",
                          api_version="2023-05-01", body={})

    with testbase.raises(AzureOperationError) as caught:
        poller.result(60)

    assert "QuotaExceeded" in str(caught.value)
    return


def test_poller_timeout_is_distinct_from_failure():
    client, session = _build_client()
    session.queue(method="PUT", match="/vnets/a",
                  response=FakeResponse(
                      status_code=201, payload={"name": "a"},
                      headers={"Azure-AsyncOperation":
                               "https://management.azure.com/op/3"}))
    for _ in range(10):
        session.queue(method="GET", match="/op/3",
                      response=FakeResponse(payload={"status": "Running"}))

    poller = client.begin(method="PUT", path="/vnets/a",
                          api_version="2023-05-01", body={})

    with testbase.raises(AzureOperationTimeout) as caught:
        poller.result(0)

    # The operation may still be running, so this must not be reported as a
    # failure.
    assert isinstance(caught.value, AzureOperationError) is False
    return


def test_location_header_is_used_when_there_is_no_async_operation():
    client, session = _build_client()
    session.queue(method="DELETE", match="/vnets/a",
                  response=FakeResponse(
                      status_code=202, text="",
                      headers={"Location":
                               "https://management.azure.com/op/4"}))
    session.queue(method="GET", match="/op/4",
                  response=FakeResponse(payload={"status": "Succeeded"}))

    poller = client.begin(method="DELETE", path="/vnets/a",
                          api_version="2023-05-01")
    poller.result(60)

    assert poller.done() is False
    return


MONITOR = ("https://management.azure.com/subscriptions/sub-123/providers/"
           "Microsoft.Resources/operationresults/abc?api-version=2021-04-01")


class SequenceSession:
    """
        Replays responses in order, whatever the URL, and records each call.
    """

    def __init__(self, responses: List[FakeResponse]) -> None:
        self.responses = list(responses)
        self.calls: List[Dict[str, Any]] = []

    def request(self, method: str, url: str, params=None, data=None,
                headers=None, timeout=None) -> FakeResponse:
        self.calls.append({"method": method, "url": url})
        rtnval = self.responses.pop(0)
        return rtnval


def test_myt094_location_monitor_keeps_polling_while_202():
    session = SequenceSession([
        FakeResponse(status_code=202, headers={"Location": MONITOR}),
        FakeResponse(status_code=202, headers={"Location": MONITOR}),
        FakeResponse(status_code=202, headers={"Location": MONITOR}),
        FakeResponse(status_code=200, payload={"id": "/x", "name": "done"}),
    ])
    client, session = _build_client(session)

    poller = client.begin(method="DELETE",
                          path="/subscriptions/sub-123/resourcegroups/rg",
                          api_version="2021-04-01")
    result = poller.result(timeout=5)

    # A Location monitor reports progress by status code: two 202 "still
    # running" answers, then the 200. One DELETE plus three GETs.
    assert len(session.calls) == 4, session.calls
    assert [call["method"] for call in session.calls[1:]] == ["GET"] * 3
    assert result.name == "done"
    return


def test_myt094_location_monitor_204_finishes_with_the_initial_body():
    session = SequenceSession([
        FakeResponse(status_code=202, headers={"Location": MONITOR}),
        FakeResponse(status_code=202),
        FakeResponse(status_code=204),
    ])
    client, session = _build_client(session)

    poller = client.begin(method="DELETE",
                          path="/subscriptions/sub-123/resourcegroups/rg",
                          api_version="2021-04-01")
    result = poller.result(timeout=5)

    assert len(session.calls) == 3
    assert result == {}
    return


def test_myt094_location_monitor_put_reads_back_the_resource():
    session = SequenceSession([
        FakeResponse(status_code=202, headers={"Location": MONITOR}),
        FakeResponse(status_code=202),
        FakeResponse(status_code=200),
        FakeResponse(payload={"name": "acct", "properties": {
            "provisioningState": "Succeeded"}}),
    ])
    client, session = _build_client(session)

    poller = client.begin(method="PUT", path="/storageAccounts/acct",
                          api_version="2023-01-01", body={})
    result = poller.result(timeout=5)

    assert session.calls[-1]["url"].endswith(
        "/storageAccounts/acct?api-version=2023-01-01")
    assert result.provisioning_state == "Succeeded"
    return


def test_myt094_location_monitor_failure_raises():
    session = SequenceSession([
        FakeResponse(status_code=202, headers={"Location": MONITOR}),
        FakeResponse(status_code=500, reason="Internal Server Error",
                     payload={"error": {"code": "InternalError",
                                        "message": "operation failed"}}),
    ])
    client, session = _build_client(session)

    poller = client.begin(method="DELETE", path="/resourcegroups/rg",
                          api_version="2021-04-01")

    with testbase.raises(AzureRequestError) as caught:
        poller.result(timeout=5)

    assert caught.value.code == "InternalError"
    return


def test_myt094_location_monitor_still_202_at_the_deadline_times_out():
    session = SequenceSession([
        FakeResponse(status_code=202, headers={"Location": MONITOR}),
        FakeResponse(status_code=202),
    ])
    client, session = _build_client(session)

    poller = client.begin(method="DELETE", path="/resourcegroups/rg",
                          api_version="2021-04-01")

    with testbase.raises(AzureOperationTimeout):
        poller.result(0)
    return


def test_location_monitor_waits_for_retry_after():
    session = SequenceSession([
        FakeResponse(status_code=202, headers={"Location": MONITOR}),
        FakeResponse(status_code=202, headers={"Retry-After": "3"}),
        FakeResponse(status_code=200),
    ])
    client, session = _build_client(session)

    slept: List[float] = []
    poller = client.begin(method="DELETE", path="/resourcegroups/rg",
                          api_version="2021-04-01")
    with unittest.mock.patch(
            "ccai.restclient.azure.azurearmclient.time.sleep",
            side_effect=slept.append):
        poller.result(timeout=60)

    # The client's poll interval is 0 here; the monitor asked for 3 seconds.
    assert slept == [3.0]
    return


def test_poll_operation_reports_status_and_retry_after():
    session = SequenceSession([
        FakeResponse(status_code=202, headers={"Retry-After": "7"}),
        FakeResponse(status_code=202, headers={
            "Retry-After": "Fri, 31 Dec 1999 23:59:59 GMT"}),
    ])
    client, session = _build_client(session)

    assert client.poll_operation(url=MONITOR) == (202, 7.0, {})
    # An HTTP-date Retry-After falls back to the poll interval.
    assert client.poll_operation(url=MONITOR) == (202, None, {})
    return


# ----------------------------------------------------------------------
# non-JSON success bodies (MYT-782)
# ----------------------------------------------------------------------

def test_myt782_non_json_success_body_is_an_error():
    client, session = _build_client()
    session.queue(method="GET", match="/virtualNetworks",
                  response=FakeResponse(
                      status_code=200,
                      text="<html><body>Proxy maintenance page</body></html>"))

    with testbase.raises(AzureRequestError) as caught:
        client.request(method="GET", path="/virtualNetworks",
                       api_version="2023-05-01")

    # An intercepting proxy's 200 page must not read as "no resources".
    assert caught.value.code == "NonJsonResponseBody"
    assert caught.value.status_code == 200
    assert "Proxy maintenance page" in caught.value.body
    return


def test_empty_success_body_is_still_an_empty_object():
    client, session = _build_client()
    session.queue(method="DELETE", match="/vnets/a",
                  response=FakeResponse(status_code=200, text=""))

    result = client.request(method="DELETE", path="/vnets/a",
                            api_version="2023-05-01")

    assert result == {}
    return


# ----------------------------------------------------------------------
# collection paths
# ----------------------------------------------------------------------

def _clients():
    client, session = _build_client()
    return build_management_clients(arm_client=client), session


def test_virtual_network_path():
    clients, session = _clients()

    clients["network"].virtual_networks.list("rg-a")

    assert session.calls[0]["url"].endswith(
        "/subscriptions/sub-123/resourceGroups/rg-a/providers/"
        "Microsoft.Network/virtualNetworks")
    return


def test_subnet_path_is_nested_under_its_network():
    clients, session = _clients()

    clients["network"].subnets.begin_create_or_update(
        resource_group_name="rg-a", virtual_network_name="vnet-a",
        subnet_name="sub-a", subnet_parameters={"properties": {}})

    assert session.calls[0]["url"].endswith(
        "Microsoft.Network/virtualNetworks/vnet-a/subnets/sub-a")
    return


def test_extension_path_is_nested_under_its_machine():
    clients, session = _clients()

    clients["compute"].virtual_machine_extensions.begin_create_or_update(
        resource_group_name="rg-a", vm_name="vm-a",
        vm_extension_name="ext-a", extension_parameters={})

    assert session.calls[0]["url"].endswith(
        "Microsoft.Compute/virtualMachines/vm-a/extensions/ext-a")
    return


def test_record_set_path_carries_the_record_type():
    clients, session = _clients()

    clients["dns"].record_sets.create_or_update(
        resource_group_name="rg-a", zone_name="example.com",
        relative_record_set_name="srv-a", record_type="A",
        parameters={"properties": {}})

    # The record type is part of the path, not the body.
    assert session.calls[0]["url"].endswith(
        "Microsoft.Network/dnsZones/example.com/A/srv-a")
    return


def test_resource_group_path_is_subscription_scoped():
    clients, session = _clients()

    clients["resource"].resource_groups.create_or_update(
        resource_group_name="rg-a", parameters={"location": "eastus"})

    assert session.calls[0]["url"].endswith(
        "/subscriptions/sub-123/resourcegroups/rg-a")
    return


def test_disk_body_keyword_is_disk():
    clients, session = _clients()

    clients["compute"].disks.begin_create_or_update(
        resource_group_name="rg-a", disk_name="disk-a",
        disk={"location": "eastus"})

    assert session.calls[0]["body"] == {"location": "eastus"}
    return


def test_storage_account_create_is_long_running():
    clients, session = _clients()
    session.queue(method="PUT", match="storageAccounts/acct",
                  response=FakeResponse(
                      status_code=202, payload={"name": "acct"},
                      headers={"Azure-AsyncOperation":
                               "https://management.azure.com/op/9"}))
    session.queue(method="GET", match="/op/9",
                  response=FakeResponse(payload={"status": "Succeeded"}))
    session.queue(method="GET", match="storageAccounts/acct",
                  response=FakeResponse(payload={"name": "acct"}))

    poller = clients["storage"].storage_accounts.begin_create(
        resource_group_name="rg-a", account_name="acct", parameters={})

    assert poller.result(60).name == "acct"
    return


_CONTAINER_PATH = ("/subscriptions/sub-123/resourceGroups/rg-a/providers/"
                   "Microsoft.Storage/storageAccounts/acct/blobServices/"
                   "default/containers")


def test_blob_container_create_path_is_nested_under_its_account():
    clients, session = _clients()

    clients["storage"].blob_containers.create(
        resource_group_name="rg-a", account_name="acct",
        container_name="cont-a", blob_container={"properties": {}})

    call = session.calls[0]
    assert call["method"] == "PUT"
    assert call["url"].endswith(_CONTAINER_PATH + "/cont-a")
    assert call["params"]["api-version"] == "2023-01-01"
    return


def test_blob_container_create_sends_the_blob_container_body():
    clients, session = _clients()

    clients["storage"].blob_containers.create(
        resource_group_name="rg-a", account_name="acct",
        container_name="cont-a",
        blob_container={"properties": {"publicAccess": "None"}})

    # The body keyword is blob_container, the SDK's spelling.
    assert session.calls[0]["body"] == {
        "properties": {"publicAccess": "None"}}
    return


def test_blob_container_create_returns_the_container():
    clients, session = _clients()
    session.queue(method="PUT", match="containers/cont-a",
                  response=FakeResponse(status_code=201,
                                        payload={"name": "cont-a"}))

    created = clients["storage"].blob_containers.create(
        resource_group_name="rg-a", account_name="acct",
        container_name="cont-a", blob_container={})

    # Container writes are synchronous: the resource, not a poller.
    assert created.name == "cont-a"
    return


def test_blob_container_create_failure_propagates():
    clients, session = _clients()
    session.queue(method="PUT", match="containers/cont-a",
                  response=FakeResponse(
                      status_code=403, reason="Forbidden",
                      payload={"error": {"code": "AuthorizationFailed",
                                         "message": "denied"}}))

    with testbase.raises(AzureRequestError) as caught:
        clients["storage"].blob_containers.create(
            resource_group_name="rg-a", account_name="acct",
            container_name="cont-a", blob_container={})

    assert caught.value.code == "AuthorizationFailed"
    return


def test_blob_container_get_path():
    clients, session = _clients()

    clients["storage"].blob_containers.get(
        resource_group_name="rg-a", account_name="acct",
        container_name="cont-a")

    call = session.calls[0]
    assert call["method"] == "GET"
    assert call["url"].endswith(_CONTAINER_PATH + "/cont-a")
    return


def test_blob_container_get_of_an_absent_container_raises_not_found():
    clients, session = _clients()
    session.queue(method="GET", match="containers/cont-a",
                  response=FakeResponse(
                      status_code=404, reason="Not Found",
                      payload={"error": {"code": "ContainerNotFound",
                                         "message": "no such container"}}))

    # Consumer code catches this name to mean "absent, create it".
    with testbase.raises(ResourceNotFoundError) as caught:
        clients["storage"].blob_containers.get(
            resource_group_name="rg-a", account_name="acct",
            container_name="cont-a")

    assert caught.value.code == "ContainerNotFound"
    return


def test_blob_container_delete_path():
    clients, session = _clients()

    clients["storage"].blob_containers.delete(
        resource_group_name="rg-a", account_name="acct",
        container_name="cont-a")

    call = session.calls[0]
    assert call["method"] == "DELETE"
    assert call["url"].endswith(_CONTAINER_PATH + "/cont-a")
    return


def test_blob_container_list_reads_the_account_collection():
    clients, session = _clients()
    session.queue(method="GET", match="default/containers",
                  response=FakeResponse(payload={
                      "value": [{"name": "cont-a"}, {"name": "cont-b"}]}))

    found = clients["storage"].blob_containers.list(
        resource_group_name="rg-a", account_name="acct")

    assert session.calls[0]["url"].endswith(_CONTAINER_PATH)
    assert [entry.name for entry in found] == ["cont-a", "cont-b"]
    return


def test_all_five_management_clients_share_one_transport():
    clients, session = _clients()

    transports = {id(entry.arm_client) for entry in clients.values()}

    # ARM is a single API; the SDK's split into packages is packaging, not
    # protocol.
    assert len(transports) == 1
    return
