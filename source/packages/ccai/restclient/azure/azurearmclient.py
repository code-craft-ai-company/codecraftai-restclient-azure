"""
    .. module:: azurearmclient
    :platform: Darwin, Linux, Unix, Windows
    :synopsis: :class:`AzureArmClient` — the signed transport for Azure
               Resource Manager, including long-running-operation polling.

    ARM is one uniform REST protocol: every resource is addressed by a path
    under ``/subscriptions/{id}/resourceGroups/{name}/providers/...``, every
    call carries an ``api-version``, collections page through ``nextLink``,
    and mutations may be long-running.

    .. moduleauthor:: Myron Walker <myron.walker@gmail.com>
"""

__author__ = "Myron Walker"
__copyright__ = "Copyright 2026, Code Craft AI LLC"
__credits__ = []


import json
import os
import time

from typing import Any, Dict, List, Optional

import requests

from ccai.restclient.azure.azurearmerror import (
    AzureOperationError, AzureOperationTimeout, AzureRequestError,
    ResourceNotFoundError
)
from ccai.restclient.azure.azureobject import AzureObject, wrap_azure_value
from ccai.restclient.azure.azuretokenprovider import AzureTokenProvider


ARM_ENDPOINT = "https://management.azure.com"

DEFAULT_TIMEOUT_SECONDS = 60.0

DEFAULT_POLL_INTERVAL_SECONDS = 5.0

DEFAULT_OPERATION_TIMEOUT_SECONDS = 1800.0

TERMINAL_SUCCESS = ("succeeded",)

TERMINAL_FAILURE = ("failed", "canceled", "cancelled")

# The two ARM operation monitors report progress differently: an
# Azure-AsyncOperation URL answers a body carrying 'status', while a Location
# URL answers by STATUS CODE (202 while running, 200/201/204 when finished).
MONITOR_ASYNC_OPERATION = "azure-asyncoperation"

MONITOR_LOCATION = "location"

# The status code a Location monitor answers while the operation is running.
LOCATION_STILL_RUNNING = 202


class LroPoller:
    """
        A handle on a long-running ARM operation.

        Mirrors the SDK's ``LROPoller`` closely enough for consumer code:
        :meth:`result` blocks until the operation reaches a terminal state and
        returns the resource.

        When ARM answers a mutation synchronously — a ``200`` or ``201`` with
        the resource and no operation headers — there is nothing to poll, so
        :meth:`result` returns immediately.  That case is common and must not
        be turned into a wait.
    """

    def __init__(self, *, client: Any, resource: AzureObject,
                 monitor_url: Optional[str] = None,
                 final_url: Optional[str] = None,
                 poll_interval: float = DEFAULT_POLL_INTERVAL_SECONDS,
                 monitor_kind: str = MONITOR_ASYNC_OPERATION
                 ) -> None:
        """
            Construct an LroPoller.

            :param client: The owning :class:`AzureArmClient`.
            :param resource: The resource body from the initial response.
            :param monitor_url: The URL reporting operation status, from the
                ``Azure-AsyncOperation`` or ``Location`` header.
            :param final_url: The URL to GET for the finished resource.
            :param poll_interval: Seconds between status checks.
            :param monitor_kind: Which header supplied ``monitor_url``:
                :data:`MONITOR_ASYNC_OPERATION` (progress is the body's
                ``status``) or :data:`MONITOR_LOCATION` (progress is the
                status code: 202 while running).
        """
        self._client = client
        self._resource: AzureObject = resource
        self._monitor_url: Optional[str] = monitor_url
        self._final_url: Optional[str] = final_url
        self._poll_interval: float = poll_interval
        self._monitor_kind: str = monitor_kind
        return

    def done(self) -> bool:
        """
            Report whether the operation needs no further polling.

            :returns: True when there is nothing to wait on.
        """
        rtnval = self._monitor_url is None
        return rtnval

    def result(self, timeout: Optional[float] = None) -> AzureObject:
        """
            Wait for the operation and return the resource.

            :param timeout: Seconds to wait before giving up.

            :returns: The resource.

            :raises: :class:`AzureOperationError` when the operation reports
                a failed or cancelled terminal state;
                :class:`AzureOperationTimeout` when it has not finished in
                time.
        """
        if self._monitor_url is None:
            rtnval = self._resource
            return rtnval

        budget = timeout
        if budget is None:
            budget = DEFAULT_OPERATION_TIMEOUT_SECONDS

        deadline = time.time() + budget

        while True:
            status_code, retry_after, payload = self._client.poll_operation(
                url=self._monitor_url)

            if self._monitor_kind == MONITOR_LOCATION:
                if status_code != LOCATION_STILL_RUNNING:
                    # 200/201 carry the result (or nothing), 204 nothing;
                    # failures were already raised by the poll.
                    rtnval = self._location_result(payload=payload)
                    return rtnval
                status = "Accepted (202)"
                self._wait_before_next_poll(deadline=deadline, budget=budget,
                                            last_status=status,
                                            retry_after=retry_after)
                continue

            status = payload.get("status", None)
            if status is None:
                # An Azure-AsyncOperation body always carries a status; one
                # without it is taken as the resource itself.
                self._resource = payload
                rtnval = self._resource
                return rtnval

            lowered = str(status).lower()

            if lowered in TERMINAL_SUCCESS:
                rtnval = self._finished_resource()
                return rtnval

            if lowered in TERMINAL_FAILURE:
                detail = self._client.describe_error(payload=payload)
                err_msg_lines = [
                    "The Azure long-running operation did not succeed."
                ]
                err_msg_lines.append("STATUS: {}".format(status))
                err_msg_lines.append("DETAIL: {}".format(detail))
                err_msg = os.linesep.join(err_msg_lines)
                raise AzureOperationError(err_msg, code=str(status))

            self._wait_before_next_poll(deadline=deadline, budget=budget,
                                        last_status=status,
                                        retry_after=retry_after)

    def _wait_before_next_poll(self, *, deadline: float, budget: float,
                               last_status: Any,
                               retry_after: Optional[float]) -> None:
        """
            Raise when the caller's budget is spent, otherwise sleep until the
            next poll.

            :param deadline: The ``time.time()`` value the budget ends at.
            :param budget: The caller's budget in seconds, for the message.
            :param last_status: The last reported status, for the message.
            :param retry_after: The monitor's ``Retry-After`` in seconds, or
                None to use the poll interval.

            :returns: ``None``

            :raises: :class:`AzureOperationTimeout` when the budget is spent.
        """
        now = time.time()
        if now >= deadline:
            err_msg_lines = [
                "Timed out waiting for an Azure long-running operation."
            ]
            err_msg_lines.append("LAST STATUS: {}".format(last_status))
            err_msg_lines.append("WAITED: {:.0f}s".format(budget))
            err_msg_lines.append(
                "The operation may still be running; this is a timeout, "
                "not a failure.")
            err_msg = os.linesep.join(err_msg_lines)
            raise AzureOperationTimeout(err_msg, code="Timeout")

        interval = self._poll_interval
        if retry_after is not None:
            interval = retry_after

        # Never sleep past the caller's deadline; the next pass reports the
        # timeout if the operation is still running.
        interval = min(interval, max(0.0, deadline - now))

        time.sleep(interval)
        return

    def _location_result(self, *, payload: AzureObject) -> AzureObject:
        """
            Produce the result once a Location monitor reports completion.

            :param payload: The monitor's final body, possibly empty.

            :returns: The resource: read back from the resource URL for a
                PUT/PATCH, otherwise the monitor's body when it carries one,
                otherwise the initial response's body.
        """
        if self._final_url is not None:
            rtnval = self._finished_resource()
            return rtnval

        if len(payload) > 0:
            self._resource = payload

        rtnval = self._resource
        return rtnval

    def _finished_resource(self) -> AzureObject:
        """
            Fetch the finished resource once the operation has succeeded.

            :returns: The resource.
        """
        if self._final_url is None:
            rtnval = self._resource
            return rtnval

        try:
            rtnval = self._client.request_absolute(method="GET",
                                                   url=self._final_url)
        except ResourceNotFoundError:
            # A successful DELETE leaves nothing to fetch.
            rtnval = self._resource
        return rtnval


class AzureArmClient:
    """
        Signed transport for Azure Resource Manager.
    """

    def __init__(self, *, subscription_id: str,
                 token_provider: AzureTokenProvider,
                 endpoint: str = ARM_ENDPOINT,
                 session: Optional[Any] = None,
                 timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
                 poll_interval: float = DEFAULT_POLL_INTERVAL_SECONDS
                 ) -> None:
        """
            Construct an AzureArmClient.

            :param subscription_id: The subscription every path is scoped to.
            :param token_provider: Supplies bearer tokens.
            :param endpoint: The ARM endpoint.
            :param session: Optional pre-built ``requests.Session`` — the
                test seam.
            :param timeout_seconds: The default per-request timeout.
            :param poll_interval: Seconds between long-running-operation
                status checks.
        """
        self._subscription_id: str = subscription_id
        self._token_provider: AzureTokenProvider = token_provider
        self._endpoint: str = endpoint.rstrip("/")
        self._timeout_seconds: float = timeout_seconds
        self._poll_interval: float = poll_interval

        if session is not None:
            self._session = session
        else:
            self._session = requests.Session()
        return

    @property
    def subscription_id(self) -> str:
        """
            Return the subscription id.

            :returns: The subscription id.
        """
        rtnval = self._subscription_id
        return rtnval

    @property
    def endpoint(self) -> str:
        """
            Return the ARM endpoint.

            :returns: The endpoint URL.
        """
        rtnval = self._endpoint
        return rtnval

    def subscription_path(self, *, tail: str = "") -> str:
        """
            Build a subscription-scoped path.

            :param tail: The remainder of the path, beginning with ``/``.

            :returns: The full path.
        """
        rtnval = "/subscriptions/{}{}".format(self._subscription_id, tail)
        return rtnval

    def request(self, *, method: str, path: str, api_version: str,
                params: Optional[Dict[str, Any]] = None,
                body: Optional[Dict[str, Any]] = None,
                timeout_seconds: Optional[float] = None) -> AzureObject:
        """
            Perform one ARM request against a path.

            :param method: The HTTP method.
            :param path: The ARM path, beginning with ``/``.
            :param api_version: The API version the resource type requires.
            :param params: Optional extra query parameters.
            :param body: Optional JSON request body.
            :param timeout_seconds: Optional per-request timeout override.

            :returns: The decoded response.
        """
        url = "{}{}".format(self._endpoint, path)

        query: Dict[str, Any] = {"api-version": api_version}
        if params is not None:
            for key, value in params.items():
                if value is not None:
                    query[key] = value

        rtnval = self.request_absolute(method=method, url=url, params=query,
                                       body=body,
                                       timeout_seconds=timeout_seconds)
        return rtnval

    def request_absolute(self, *, method: str, url: str,
                         params: Optional[Dict[str, Any]] = None,
                         body: Optional[Dict[str, Any]] = None,
                         timeout_seconds: Optional[float] = None
                         ) -> AzureObject:
        """
            Perform one ARM request against an absolute URL.

            Used for ``nextLink`` pagination and operation-status URLs, which
            ARM returns fully qualified and already carrying their query
            string.

            :param method: The HTTP method.
            :param url: The absolute URL.
            :param params: Optional query parameters.
            :param body: Optional JSON request body.
            :param timeout_seconds: Optional per-request timeout override.

            :returns: The decoded response.

            :raises: :class:`ResourceNotFoundError` on 404, otherwise
                :class:`AzureRequestError` on a non-success status.
        """
        response = self._send(method=method, url=url, params=params,
                              body=body, timeout_seconds=timeout_seconds)

        rtnval = self._decode(response=response, method=method, url=url)
        return rtnval

    def poll_operation(self, *, url: str) -> Any:
        """
            GET a long-running-operation monitor URL, keeping what the
            decoded body alone loses: the status code, which is how a
            ``Location`` monitor reports progress, and ``Retry-After``.

            :param url: The absolute monitor URL.

            :returns: A ``(status_code, retry_after, payload)`` triple;
                ``retry_after`` is seconds, or None when the header is absent
                or not a number of seconds.

            :raises: :class:`ResourceNotFoundError` on 404, otherwise
                :class:`AzureRequestError` on a non-success status.
        """
        response = self._send(method="GET", url=url)

        payload = self._decode(response=response, method="GET", url=url)

        status_code = getattr(response, "status_code", 0)

        retry_after = None
        headers = getattr(response, "headers", None) or {}
        found = self._header_of(headers=headers, name="retry-after")
        if found is not None:
            try:
                retry_after = max(0.0, float(found.strip()))
            except ValueError:
                # An HTTP-date Retry-After is allowed by RFC 9110; the poll
                # interval is used instead of parsing it.
                retry_after = None

        rtnval = (status_code, retry_after, payload)
        return rtnval

    def _send(self, *, method: str, url: str,
              params: Optional[Dict[str, Any]] = None,
              body: Optional[Dict[str, Any]] = None,
              timeout_seconds: Optional[float] = None) -> Any:
        """
            Send one authenticated request.

            :returns: The raw response.
        """
        headers: Dict[str, str] = {
            "Authorization": "Bearer {}".format(self._token_provider.token()),
            "Accept": "application/json",
        }

        payload = None
        if body is not None:
            payload = json.dumps(body)
            headers["Content-Type"] = "application/json"

        timeout = timeout_seconds
        if timeout is None:
            timeout = self._timeout_seconds

        rtnval = self._session.request(method, url, params=params or {},
                                       data=payload, headers=headers,
                                       timeout=timeout)
        return rtnval

    def _decode(self, *, response: Any, method: str,
                url: str) -> AzureObject:
        """
            Validate and decode a response.

            :returns: The decoded body, empty when there is none.

            :raises: :class:`AzureRequestError` for a non-success status, and
                for a success response whose body is not JSON (an
                intercepting proxy's HTML page, a truncated body), which must
                not read as an empty answer.
        """
        status = getattr(response, "status_code", 0)

        if status < 200 or status >= 300:
            text = getattr(response, "text", "")
            code, message = self._error_of(response=response)

            err_msg_lines = ["The Azure Resource Manager request failed."]
            err_msg_lines.append("METHOD: {}".format(method))
            err_msg_lines.append("URL: {}".format(url))
            err_msg_lines.append("STATUS: {}".format(status))
            err_msg_lines.append("CODE: {}".format(code))
            err_msg_lines.append("MESSAGE: {}".format(message))
            err_msg = os.linesep.join(err_msg_lines)

            if status == 404:
                raise ResourceNotFoundError(err_msg, status_code=status,
                                            code=code, body=text)

            raise AzureRequestError(err_msg, status_code=status, code=code,
                                    body=text)

        text = getattr(response, "text", "")
        if text is None or len(text.strip()) == 0:
            rtnval = AzureObject()
            return rtnval

        try:
            decoded = response.json()
        except ValueError as xcpt:
            excerpt = text.strip()[:200]

            err_msg_lines = ["The Azure Resource Manager answered with a "
                             "body that is not JSON."]
            err_msg_lines.append("METHOD: {}".format(method))
            err_msg_lines.append("URL: {}".format(url))
            err_msg_lines.append("STATUS: {}".format(status))
            err_msg_lines.append("BODY: {}".format(excerpt))
            err_msg = os.linesep.join(err_msg_lines)

            raise AzureRequestError(err_msg, status_code=status,
                                    code="NonJsonResponseBody",
                                    body=text) from xcpt

        wrapped = wrap_azure_value(decoded)
        if isinstance(wrapped, AzureObject) is True:
            rtnval = wrapped
            return rtnval

        rtnval = AzureObject({"value": wrapped})
        return rtnval

    def _error_of(self, *, response: Any) -> Any:
        """
            Pull the ARM error code and message out of a failed response.

            ARM nests them under ``error``, which is far more useful than the
            HTTP phrase — ``ResourceGroupNotFound`` says exactly what is
            wrong.

            :returns: A ``(code, message)`` pair.
        """
        fallback = getattr(response, "reason", "")

        try:
            decoded = response.json()
        except Exception:
            rtnval = ("", fallback)
            return rtnval

        if isinstance(decoded, dict) is False:
            rtnval = ("", fallback)
            return rtnval

        error = decoded.get("error", None)
        if isinstance(error, dict) is False:
            rtnval = ("", str(decoded.get("message", fallback)))
            return rtnval

        rtnval = (str(error.get("code", "")),
                  str(error.get("message", fallback)))
        return rtnval

    def describe_error(self, *, payload: AzureObject) -> str:
        """
            Render the error carried by a failed operation-status body.

            :param payload: The operation status body.

            :returns: A human-readable description.
        """
        error = payload.get("error", None)
        if isinstance(error, dict) is True:
            rtnval = "{}: {}".format(error.get("code", ""),
                                     error.get("message", ""))
            return rtnval

        rtnval = str(payload.get("status", "unknown"))
        return rtnval

    def begin(self, *, method: str, path: str, api_version: str,
              body: Optional[Dict[str, Any]] = None,
              params: Optional[Dict[str, Any]] = None) -> LroPoller:
        """
            Start a possibly long-running mutation.

            :param method: The HTTP method.
            :param path: The ARM path.
            :param api_version: The API version.
            :param body: Optional JSON request body.
            :param params: Optional extra query parameters.

            :returns: An :class:`LroPoller`.  When ARM answered
                synchronously the poller is already done and
                :meth:`LroPoller.result` returns without waiting.
        """
        url = "{}{}".format(self._endpoint, path)

        query: Dict[str, Any] = {"api-version": api_version}
        if params is not None:
            for key, value in params.items():
                if value is not None:
                    query[key] = value

        response = self._send(method=method, url=url, params=query,
                              body=body)
        resource = self._decode(response=response, method=method, url=url)

        headers = getattr(response, "headers", None) or {}
        monitor_kind = MONITOR_ASYNC_OPERATION
        monitor = self._header_of(headers=headers,
                                  name="azure-asyncoperation")
        if monitor is None:
            monitor_kind = MONITOR_LOCATION
            monitor = self._header_of(headers=headers, name="location")

        final_url = None
        if method.upper() in ("PUT", "PATCH"):
            # A PUT's finished state is read back from the resource URL, not
            # from the operation monitor, which only reports status.
            final_url = "{}?api-version={}".format(url, api_version)

        rtnval = LroPoller(client=self, resource=resource,
                           monitor_url=monitor, final_url=final_url,
                           poll_interval=self._poll_interval,
                           monitor_kind=monitor_kind)
        return rtnval

    def _header_of(self, *, headers: Any, name: str) -> Optional[str]:
        """
            Read a header case-insensitively.

            :param headers: The response headers.
            :param name: The lowercase header name.

            :returns: The header value, or None.
        """
        getter = getattr(headers, "get", None)
        if getter is not None:
            found = getter(name, None)
            if found is not None:
                rtnval = str(found)
                return rtnval

        for key in getattr(headers, "keys", lambda: [])():
            if str(key).lower() == name:
                rtnval = str(headers[key])
                return rtnval

        rtnval = None
        return rtnval

    def paginate(self, *, path: str, api_version: str,
                 params: Optional[Dict[str, Any]] = None
                 ) -> List[AzureObject]:
        """
            Walk every page of a collection and return the entries.

            ARM pages with a fully-qualified ``nextLink``.  A caller listing a
            collection expects all of it — a truncated listing under-reports
            owned resources, which on a teardown path means leaked
            infrastructure.

            :param path: The collection path.
            :param api_version: The API version.
            :param params: Optional extra query parameters.

            :returns: The concatenated entries.
        """
        collected: List[AzureObject] = []

        payload = self.request(method="GET", path=path,
                               api_version=api_version, params=params)

        while True:
            entries = payload.get("value", None)
            if entries is None:
                break
            collected.extend([wrap_azure_value(entry) for entry in entries])

            following = payload.get("nextLink", None)
            if following is None or len(str(following)) == 0:
                break

            payload = self.request_absolute(method="GET",
                                            url=str(following))

        rtnval = collected
        return rtnval
