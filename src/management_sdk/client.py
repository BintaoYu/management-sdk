"""Synchronous management client for Apps."""
import json
import math
import re
import time
from urllib.parse import urlsplit
import uuid
from typing import Any, Optional

from .transport import SocketFailure, ensure_request_size, exchange

DEFAULT_ENDPOINT = "tcp://127.0.0.1:8081"
PROTOCOL = "apps-management/1"
_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")
_READ_ONLY_BODIES = {("parameters", "read"), ("topology", "plan")}
_UNKNOWN_CODES = {"RD_UNREACHABLE", "RD_ENVELOPE", "RD_RESPONSE_SIZE", "RD_OPERATION_INCOMPLETE", "MG_OUTCOME_UNKNOWN"}


def _encode(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")


def _unique_fields(pairs: list) -> dict:
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError(f"Duplicate JSON field: {key}")
        value[key] = item
    return value


def _invalid_constant(value: str) -> None:
    raise ValueError(f"Invalid JSON constant: {value}")


class ManagementError(Exception):
    """Typed Apps or socket failure, with the command's correlation ID."""

    def __init__(self, message: str, *, code: str, http_status: Optional[int] = None,
                 request_id: Optional[str] = None, details: Any = None,
                 response: Any = None, outcome_unknown: bool = False):
        super().__init__(message)
        self.code, self.status, self.request_id = code, http_status, request_id
        self.http_status = self.status  # Compatibility with the 0.5 exception API.
        self.details = {} if details is None else details
        self.response, self.outcome_unknown = response, outcome_unknown

    def __str__(self):
        return f"{self.code}: {super().__str__()} (status {self.status}, request {self.request_id})"


class ManagementClient:
    """Connect to Apps over TCP or UDP. Use one client for sequential calls."""

    def __init__(self, base_url: str = DEFAULT_ENDPOINT, *, timeout: float = 10.0,
                 runtime_id: Optional[str] = None):
        parsed = urlsplit(base_url)
        if (parsed.scheme not in ("tcp", "udp") or not parsed.hostname or ":" in parsed.hostname
                or parsed.username is not None or parsed.password is not None
                or parsed.query or parsed.fragment or parsed.path not in ("", "/")
                or parsed.port == 0 or parsed.netloc.endswith(":")):
            raise ValueError("base_url must be a tcp:// or udp:// Apps endpoint with an IPv4 address or hostname")
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("timeout must be a finite positive number of seconds")
        if runtime_id is not None and (not isinstance(runtime_id, str) or not _IDENTIFIER.fullmatch(runtime_id)):
            raise ValueError("runtime_id must be a configured Runtime identifier")
        self.base_url, self.timeout = base_url.rstrip("/"), timeout
        self.transport = parsed.scheme
        self._address = (parsed.hostname, 8081 if parsed.port is None else parsed.port)
        self.runtime_id = runtime_id
        self._context = None
        self._last_request_id = None

    def _request(self, operation: tuple, body=None, *, current: bool = True):
        mutating = body is not None and operation not in _READ_ONLY_BODIES
        identity = "sdk-" + uuid.uuid4().hex
        request = {"api": PROTOCOL, "operation": operation, "request_id": identity,
                   "runtime_id": self.runtime_id, "context": self._context, "body": body}
        if self.transport == "udp":
            request["sent_at"] = int(time.time())
        try:
            data = _encode(request)
            ensure_request_size(data, self.transport)
            if current and self._context is None:
                session = self._request(("session",), current=False)
                context = session.get("context") if isinstance(session, dict) else None
                if (not isinstance(session, dict) or set(session) != {"context"}
                        or (context is not None and (not isinstance(context, str) or not _IDENTIFIER.fullmatch(context)))):
                    raise ManagementError("Invalid Apps management session", code="SDK_PROTOCOL", http_status=200,
                                          request_id=self._last_request_id, response=session)
                self._context = request["context"] = context
                if self.transport == "udp":
                    request["sent_at"] = int(time.time())
                data = _encode(request)
            self._last_request_id = identity
            raw = exchange(self._address, self.transport, data, self.timeout)
        except SocketFailure as error:
            raise ManagementError(str(error), code=error.code, request_id=identity,
                                  details={"path": "/".join(operation)},
                                  outcome_unknown=mutating and error.possibly_sent) from error

        try:
            value = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_fields, parse_constant=_invalid_constant)
        except (ValueError, RecursionError) as error:
            raise ManagementError("Apps returned invalid JSON", code="SDK_PROTOCOL", request_id=identity,
                                  outcome_unknown=mutating) from error
        status = value.get("status") if isinstance(value, dict) else None
        if (not isinstance(value, dict) or value.get("api") != PROTOCOL
                or type(value.get("schema_version")) is not int or value["schema_version"] != 1
                or type(status) is not int or not 200 <= status <= 599
                or type(value.get("ok")) is not bool or value["ok"] != (status < 300)
                or value.get("request_id") != identity):
            raise ManagementError("Invalid Apps response or request ID mismatch", code="SDK_PROTOCOL",
                                  request_id=identity, response=value, outcome_unknown=mutating)
        if not value["ok"]:
            error = value.get("error")
            if not isinstance(error, dict) or not isinstance(error.get("code"), str):
                raise ManagementError("Invalid Apps error envelope", code="SDK_PROTOCOL", http_status=status,
                                      request_id=identity, response=value, outcome_unknown=mutating)
            raise ManagementError(error.get("message", "Apps rejected request"), code=error["code"],
                                  http_status=status, request_id=identity, details=error.get("details"),
                                  response=value, outcome_unknown=mutating and (status >= 500 or error["code"] in _UNKNOWN_CODES))
        if "result" not in value:
            raise ManagementError("Apps response has no result", code="SDK_PROTOCOL", http_status=status,
                                  request_id=identity, response=value, outcome_unknown=mutating)
        return value["result"]

    def list_block_types(self) -> list:
        return self._request(("types",), current=False)

    def list_runtimes(self) -> list:
        return self._request(("runtimes",), current=False)

    def get_block_type(self, name: str) -> dict:
        if not isinstance(name, str) or not name:
            raise ValueError("name must be a nonempty name from list_block_types()")
        return self._request(("types", name), current=False)

    def list_instances(self) -> list:
        return self._request(("instances",))

    def get_connections(self) -> list:
        return self._request(("connections",))

    def get_status(self) -> dict:
        return self._request(("status",))

    def create_connection(self, source: str, destination: str) -> dict:
        return self._request(("connections", "create"), {"source": source, "destination": destination})

    def delete_connection(self, source: str, destination: str) -> dict:
        return self._request(("connections", "delete"), {"source": source, "destination": destination})

    def plan_topology_update(self, changes: list, *, expected_revision: int) -> dict:
        """Read-only candidate validation; review before explicitly applying."""
        return self._request(("topology", "plan"), {"changes": changes, "expected_revision": expected_revision})

    def apply_topology_update(self, changes: list, *, expected_revision: int,
                              activation_id: str, plan_sha256: Optional[str] = None,
                              plan_and_apply: bool = False, timeout_ms: int = 5000) -> dict:
        """Apply a reviewed plan or explicitly send one change list to a single Runtime."""
        if type(plan_and_apply) is not bool or plan_and_apply == (plan_sha256 is not None):
            raise ValueError("choose a reviewed plan_sha256 or explicit plan_and_apply")
        return self._request(("topology", "apply"), {"changes": changes, "expected_revision": expected_revision,
            **({"plan_and_apply": True} if plan_and_apply else {"plan_sha256": plan_sha256}),
            "activation_id": activation_id, "timeout_ms": timeout_ms})

    def recover_topology_update(self, transaction_id: str, *, action: str, timeout_ms: int = 5000) -> dict:
        """Request abort/finish of the transaction observed in get_status()."""
        if action not in ("abort", "finish"):
            raise ValueError("action must be abort or finish")
        return self._request(("topology", "recover"), {"transaction_id": transaction_id, "action": action, "timeout_ms": timeout_ms})

    def read_parameter(self, reference: str) -> Any:
        return self._request(("parameters", "read"), {"reference": reference})

    def write_parameter(self, reference: str, value: Any) -> dict:
        return self._request(("parameters", "write"), {"reference": reference, "value": value})

    def trigger_event(self, reference: str) -> dict:
        return self._request(("events", "trigger"), {"reference": reference})

    def create_function_block(self, reference: str) -> dict:
        """Construct a fresh IDLE object at a vacant managed declaration."""
        return self._request(("function-blocks", "create"), {"reference": reference})

    def migrate_function_block(self, source: str, destination: str) -> dict:
        """Create, switch a shared inbox and retire the source in one operation."""
        return self._request(("function-blocks", "migrate"), {"source": source, "destination": destination})

    def switch_function_block(self, reference: str) -> dict:
        """Acquire the shared inbox and business state of this prepared target."""
        return self._request(("function-blocks", "switch"), {"reference": reference})

    def delete_function_block(self, reference: str) -> dict:
        """Remove an inactive detached instance or retire a switched-out executor."""
        return self._request(("function-blocks", "delete"), {"reference": reference})

    def start_function_block(self, reference: str) -> dict:
        return self._request(("function-blocks", "start"), {"reference": reference})

    def stop_function_block(self, reference: str) -> dict:
        return self._request(("function-blocks", "stop"), {"reference": reference})

    def kill_function_block(self, reference: str) -> dict:
        return self._request(("function-blocks", "kill"), {"reference": reference})

    def reset_function_block(self, reference: str) -> dict:
        return self._request(("function-blocks", "reset"), {"reference": reference})
