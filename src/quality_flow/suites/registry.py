"""Validated, immutable definitions of executable test suites."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, field
import json
from pathlib import Path
from types import MappingProxyType
from typing import Any, Literal, Mapping

import yaml
from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError


MAX_REQUEST_BODY_BYTES = 65_536


class SuiteRegistryError(ValueError):
    """Base class for invalid suite registry data."""


class UnknownSuiteError(SuiteRegistryError):
    """Raised when a requested suite id is not registered."""


class InvalidSuiteParameter(SuiteRegistryError):
    """Raised when a suite parameter is not explicitly allowlisted."""


class InvalidSuiteRequestBody(SuiteRegistryError):
    """Raised when a business request body violates its suite contract."""


@dataclass(frozen=True)
class GatePolicy:
    min_pass_rate: float = 1.0
    max_failures: int = 0
    max_error_rate: float | None = None
    max_p95_ms: float | None = None
    min_requests: int | None = None
    required_cases: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        cases = self.required_cases
        if (
            not isinstance(cases, (list, tuple))
            or any(not isinstance(node, str) or not node.strip() for node in cases)
            or len(cases) != len(set(cases))
        ):
            raise ValueError("required_cases must be a sequence of distinct case IDs")
        object.__setattr__(self, "required_cases", tuple(cases))


@dataclass(frozen=True)
class RetryPolicy:
    max_attempts: int = 1
    retry_on: frozenset[str] = frozenset()


@dataclass(frozen=True)
class RequestBodyDefinition:
    required: bool
    schema: Mapping[str, Any]
    example: Mapping[str, Any]

    def __post_init__(self) -> None:
        schema = deepcopy(dict(self.schema))
        example = deepcopy(dict(self.example))
        try:
            Draft202012Validator.check_schema(schema)
        except SchemaError as error:
            raise SuiteRegistryError("request_body schema is invalid") from error
        object.__setattr__(self, "schema", MappingProxyType(schema))
        object.__setattr__(self, "example", MappingProxyType(example))

    def validate(self, value: Mapping[str, Any]) -> dict[str, Any]:
        payload = deepcopy(dict(value))
        encoded = json.dumps(
            payload, ensure_ascii=False, separators=(",", ":")
        ).encode("utf-8")
        if len(encoded) > MAX_REQUEST_BODY_BYTES:
            raise InvalidSuiteRequestBody(
                f"request_body exceeds {MAX_REQUEST_BODY_BYTES} bytes"
            )
        errors = sorted(
            Draft202012Validator(dict(self.schema)).iter_errors(payload),
            key=lambda error: list(error.absolute_path),
        )
        if errors:
            error = errors[0]
            field_path = ".".join(str(part) for part in error.absolute_path)
            location = f" at request_body.{field_path}" if field_path else " in request_body"
            raise InvalidSuiteRequestBody(f"Invalid request_body{location}: {error.message}")
        return payload


@dataclass(frozen=True)
class SuiteDefinition:
    suite_id: str
    runner_type: Literal["pytest", "locust", "workflow", "agent_eval"]
    working_directory: Path
    argv: tuple[str, ...]
    timeout_seconds: int
    allowed_parameters: Mapping[str, tuple[str, ...]]
    gate_policy: GatePolicy
    retry_policy: RetryPolicy
    source_revision: str
    test_type: Literal["api", "performance", "agent"] = "api"
    request_body: RequestBodyDefinition | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "working_directory", self.working_directory.resolve())
        object.__setattr__(self, "argv", tuple(self.argv))
        object.__setattr__(
            self,
            "allowed_parameters",
            MappingProxyType(
                {name: tuple(values) for name, values in self.allowed_parameters.items()}
            ),
        )

    def resolve_parameters(self, supplied: Mapping[str, str]) -> dict[str, str]:
        resolved: dict[str, str] = {}
        for name, value in supplied.items():
            if name not in self.allowed_parameters:
                raise InvalidSuiteParameter(f"Unknown parameter: {name}")
            if value not in self.allowed_parameters[name]:
                raise InvalidSuiteParameter(
                    f"Value {value!r} is not allowlisted for parameter {name!r}"
                )
            resolved[name] = value
        return resolved

    def resolve_request_body(
        self, supplied: Mapping[str, Any] | None
    ) -> dict[str, Any] | None:
        if supplied is None:
            if self.request_body is not None and self.request_body.required:
                raise InvalidSuiteRequestBody("request_body is required")
            return None
        if self.request_body is None:
            raise InvalidSuiteRequestBody(
                f"Suite {self.suite_id!r} does not accept a request_body"
            )
        return self.request_body.validate(supplied)


@dataclass(frozen=True)
class SuiteRegistry:
    _suites: Mapping[str, SuiteDefinition] = field(repr=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "_suites", MappingProxyType(dict(self._suites)))

    def __len__(self) -> int:
        return len(self._suites)

    @classmethod
    def from_yaml(cls, path: Path, project_root: Path) -> "SuiteRegistry":
        root = project_root.resolve()
        with path.open(encoding="utf-8") as registry_file:
            data = yaml.safe_load(registry_file)

        if not isinstance(data, dict):
            raise SuiteRegistryError("Suite registry must be a mapping")
        raw_suites = data.get("suites")
        if not isinstance(raw_suites, dict):
            raise SuiteRegistryError("'suites' must be a mapping keyed by suite id")

        suites = {
            suite_id: cls._parse_suite(suite_id, raw_suite, root)
            for suite_id, raw_suite in raw_suites.items()
        }
        return cls(suites)

    @staticmethod
    def _parse_suite(
        suite_id: object, raw_suite: object, project_root: Path
    ) -> SuiteDefinition:
        if not isinstance(suite_id, str) or not suite_id:
            raise SuiteRegistryError("Suite ids must be non-empty strings")
        if not isinstance(raw_suite, dict):
            raise SuiteRegistryError(f"Suite {suite_id!r} must be a mapping")

        runner_type = raw_suite.get("runner_type")
        if runner_type not in ("pytest", "locust", "workflow", "agent_eval"):
            raise SuiteRegistryError(f"Suite {suite_id!r} has an invalid runner type")

        working_directory = SuiteRegistry._resolve_working_directory(
            raw_suite.get("working_directory"), project_root
        )
        argv = SuiteRegistry._parse_argv(raw_suite.get("argv"), suite_id)
        allowed_parameters = SuiteRegistry._parse_allowed_parameters(
            raw_suite.get("allowed_parameters", {}), suite_id
        )
        timeout_seconds = raw_suite.get("timeout_seconds")
        if isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, int) or timeout_seconds <= 0:
            raise SuiteRegistryError(f"Suite {suite_id!r} needs a positive timeout_seconds")

        source_revision = raw_suite.get("source_revision")
        if not isinstance(source_revision, str) or not source_revision:
            raise SuiteRegistryError(f"Suite {suite_id!r} needs a source_revision")

        gate_data = raw_suite.get("gate_policy", {})
        if not isinstance(gate_data, dict):
            raise SuiteRegistryError(f"Suite {suite_id!r} gate_policy must be a mapping")
        try:
            gate_policy = GatePolicy(**gate_data)
            if "required_cases" in gate_data and (
                runner_type != "pytest" or not gate_policy.required_cases
            ):
                raise ValueError("required_cases needs a non-empty pytest inventory")
        except (TypeError, ValueError) as error:
            raise SuiteRegistryError(f"Suite {suite_id!r} has an invalid gate_policy") from error

        retry_policy = SuiteRegistry._parse_retry_policy(
            raw_suite.get("retry_policy"), suite_id
        )
        default_test_type = (
            "performance"
            if runner_type == "locust"
            else "agent"
            if runner_type == "agent_eval"
            else "api"
        )
        test_type = raw_suite.get("test_type", default_test_type)
        if test_type not in ("api", "performance", "agent"):
            raise SuiteRegistryError(f"Suite {suite_id!r} has an invalid test_type")
        request_body = SuiteRegistry._parse_request_body(
            raw_suite.get("request_body"), suite_id
        )

        return SuiteDefinition(
            suite_id=suite_id,
            runner_type=runner_type,
            working_directory=working_directory,
            argv=argv,
            timeout_seconds=timeout_seconds,
            allowed_parameters=allowed_parameters,
            gate_policy=gate_policy,
            retry_policy=retry_policy,
            source_revision=source_revision,
            test_type=test_type,
            request_body=request_body,
        )

    @staticmethod
    def _parse_request_body(
        raw_definition: object, suite_id: str
    ) -> RequestBodyDefinition | None:
        if raw_definition is None:
            return None
        if not isinstance(raw_definition, dict) or set(raw_definition) - {
            "required",
            "schema",
            "example",
        }:
            raise SuiteRegistryError(
                f"Suite {suite_id!r} has an invalid request_body definition"
            )
        required = raw_definition.get("required", False)
        schema = raw_definition.get("schema")
        example = raw_definition.get("example")
        if type(required) is not bool or not isinstance(schema, dict) or not isinstance(
            example, dict
        ):
            raise SuiteRegistryError(
                f"Suite {suite_id!r} request_body needs required, schema, and example"
            )
        definition = RequestBodyDefinition(
            required=required,
            schema=schema,
            example=example,
        )
        try:
            definition.validate(example)
        except InvalidSuiteRequestBody as error:
            raise SuiteRegistryError(
                f"Suite {suite_id!r} request_body example is invalid: {error}"
            ) from error
        return definition

    @staticmethod
    def _parse_retry_policy(raw_policy: object, suite_id: str) -> RetryPolicy:
        if raw_policy is None:
            return RetryPolicy()
        if not isinstance(raw_policy, dict) or set(raw_policy) - {
            "max_attempts",
            "retry_on",
        }:
            raise SuiteRegistryError(f"Suite {suite_id!r} has an invalid retry_policy")
        max_attempts = raw_policy.get("max_attempts", 1)
        retry_on = raw_policy.get("retry_on", [])
        if type(max_attempts) is not int or max_attempts not in (1, 2):
            raise SuiteRegistryError(
                f"Suite {suite_id!r} retry_policy max_attempts must be 1 or 2"
            )
        if isinstance(retry_on, str) or not isinstance(retry_on, list):
            raise SuiteRegistryError(
                f"Suite {suite_id!r} retry_policy retry_on must be a list"
            )
        if not all(reason == "worker_lost" for reason in retry_on):
            raise SuiteRegistryError(
                f"Suite {suite_id!r} retry_policy contains an unknown reason"
            )
        reasons = frozenset(retry_on)
        if reasons and max_attempts != 2:
            raise SuiteRegistryError(
                f"Suite {suite_id!r} retry_policy needs max_attempts 2"
            )
        return RetryPolicy(max_attempts=max_attempts, retry_on=reasons)

    @staticmethod
    def _resolve_working_directory(raw_path: object, project_root: Path) -> Path:
        if not isinstance(raw_path, str) or not raw_path:
            raise SuiteRegistryError("working_directory must be a non-empty relative path")
        candidate = Path(raw_path)
        if candidate.is_absolute() or ".." in candidate.parts:
            raise SuiteRegistryError("working_directory must not escape the project root")
        resolved = (project_root / candidate).resolve()
        try:
            resolved.relative_to(project_root)
        except ValueError as error:
            raise SuiteRegistryError("working_directory must stay inside the project root") from error
        return resolved

    @staticmethod
    def _parse_argv(raw_argv: object, suite_id: str) -> tuple[str, ...]:
        if isinstance(raw_argv, str) or not isinstance(raw_argv, list) or not raw_argv:
            raise SuiteRegistryError(f"Suite {suite_id!r} argv must be a non-empty argument list")
        if not all(isinstance(argument, str) and argument for argument in raw_argv):
            raise SuiteRegistryError(f"Suite {suite_id!r} argv entries must be non-empty strings")
        return tuple(raw_argv)

    @staticmethod
    def _parse_allowed_parameters(
        raw_parameters: object, suite_id: str
    ) -> dict[str, tuple[str, ...]]:
        if not isinstance(raw_parameters, dict):
            raise SuiteRegistryError(
                f"Suite {suite_id!r} allowed_parameters must be a mapping"
            )
        parsed: dict[str, tuple[str, ...]] = {}
        for name, values in raw_parameters.items():
            if not isinstance(name, str) or not name:
                raise SuiteRegistryError("Parameter names must be non-empty strings")
            if isinstance(values, str) or not isinstance(values, list) or not values:
                raise SuiteRegistryError(
                    f"Parameter {name!r} needs a non-empty explicit allowlist"
                )
            if not all(isinstance(value, str) for value in values):
                raise SuiteRegistryError(
                    f"Parameter {name!r} allowlist values must be strings"
                )
            parsed[name] = tuple(values)
        return parsed

    def get(self, suite_id: str) -> SuiteDefinition:
        try:
            return self._suites[suite_id]
        except KeyError as error:
            raise UnknownSuiteError(f"Unknown suite: {suite_id}") from error

    def all(self) -> tuple[SuiteDefinition, ...]:
        """Return definitions in a stable order without exposing the registry mapping."""
        return tuple(self._suites[suite_id] for suite_id in sorted(self._suites))
