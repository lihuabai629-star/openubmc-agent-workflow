#!/usr/bin/env python3
"""Save default or target credentials locally from private stdin JSON without a browser page."""

from __future__ import annotations

import argparse
import ipaddress
import json
import os
from pathlib import Path
import sys
import uuid


ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "openubmc-target-runtime"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from openubmc_target_runtime.configuration import (
    ConfigurationConflict,
    ConfigurationError,
    LocalConfigurationStore,
    device_associations,
)
from openubmc_target_runtime.credential_file import CredentialFileError, read_private_text
from openubmc_target_runtime.credentials import CredentialConfigurationError, LocalCredentialSource
from config_page import import_legacy_targets


class DefaultUserMissingError(ConfigurationError):
    pass


class ExistingAssociationConflict(ConfigurationConflict):
    def __init__(self, existing_os_ip: str):
        super().__init__("BMC already has a different OS association")
        self.existing_os_ip = existing_os_ip


def _open_store(source_path: Path | None) -> tuple[LocalConfigurationStore, dict, dict, str | None]:
    source = LocalCredentialSource(config_path=source_path).select_path()
    if source is None:
        config_home = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
        source = config_home / "openubmc" / "credentials.json"
    store = LocalConfigurationStore(source, kind="targets")
    status = store.status()
    if status["revision"] != status["active_revision"]:
        raise ConfigurationConflict("A saved draft is pending activation")
    source_text = None
    if status["active_revision"] is not None:
        config = store.read_active()
    elif source.exists() or source.is_symlink():
        source_text = read_private_text(source, max_bytes=1024 * 1024)
        config = (
            json.loads(source_text)
            if source_text.lstrip().startswith("{")
            else import_legacy_targets(source_text)
        )
    else:
        config = {"schema_version": 1}
    config.setdefault("credentials", {})
    config.setdefault("defaults", {})
    config.setdefault("targets", {})
    return store, status, config, source_text


def _default_user_for_purpose(config: dict, purpose: str, transports: tuple[str, ...]) -> str | None:
    defaults = config.get("defaults", {})
    records = config.get("credentials", {})
    purpose_refs = defaults.get(purpose, {})
    if not isinstance(purpose_refs, dict):
        return None
    for transport in (*transports, "ssh", "redfish"):
        ref = purpose_refs.get(transport)
        if isinstance(ref, str) and ref in records:
            user = records[ref].get("user", "")
            if isinstance(user, str) and user.strip():
                return user.strip()
    return None


def _validate_secret_field(value: object, name: str) -> str:
    if not isinstance(value, str) or "\x00" in value:
        raise ConfigurationError(f"Credential {name} must be a string")
    return value


def _upsert_record(records: dict, preferred_name: str, record: dict[str, str]) -> str:
    existing = next((name for name, val in records.items() if val == record), None)
    if existing is not None:
        return existing
    if preferred_name not in records:
        records[preferred_name] = record
        return preferred_name
    # Reuse preferred_name if nothing else references it; otherwise allocate unique key
    name = f"{preferred_name}-{uuid.uuid4().hex[:8]}"
    records[name] = record
    return name


def save_default_credentials(
    *,
    payload: dict,
    source_path: Path | None = None,
) -> dict[str, object]:
    if not isinstance(payload, dict):
        raise ConfigurationError("Default credential payload must be a JSON object")
    bmc = payload.get("bmc")
    os_cred = payload.get("os")
    if bmc is None and os_cred is None:
        raise ConfigurationError("Provide at least one of bmc or os default credentials")

    store, status, config, source_text = _open_store(source_path)
    records = config["credentials"]
    defaults = config["defaults"]
    updated_purposes: list[str] = []

    if bmc is not None:
        if not isinstance(bmc, dict):
            raise ConfigurationError("bmc default credentials must be an object")
        user = _validate_secret_field(bmc.get("user", ""), "user").strip()
        password = _validate_secret_field(bmc.get("password", ""), "password")
        if not user or not password:
            raise ConfigurationError("bmc default credentials require user and password")
        records["default-bmc"] = {"user": user, "password": password}
        defaults["bmc"] = {"ssh": "default-bmc", "redfish": "default-bmc"}
        updated_purposes.append("bmc")

    if os_cred is not None:
        if not isinstance(os_cred, dict):
            raise ConfigurationError("os default credentials must be an object")
        user = _validate_secret_field(os_cred.get("user", ""), "user").strip()
        password = _validate_secret_field(os_cred.get("password", ""), "password")
        if not user or not password:
            raise ConfigurationError("os default credentials require user and password")
        records["default-os"] = {"user": user, "password": password}
        defaults.setdefault("os", {})["ssh"] = "default-os"
        updated_purposes.append("os")

    committed = store.save_and_activate(
        config,
        expected_revision=status["revision"],
        expected_active_revision=status["active_revision"],
        expected_source_text=source_text,
    )
    return {
        "saved": True,
        "scope": "defaults",
        "purposes": updated_purposes,
        "revision": committed["active_revision"],
    }


def save_target_credentials(
    *,
    target: str,
    purpose: str,
    transport: str | None,
    payload: dict,
    os_ip: str | None = None,
    confirm_same_device: bool = False,
    replace_existing: bool = False,
    expected_os_ip: str | None = None,
    source_path: Path | None = None,
) -> dict[str, object]:
    if not isinstance(payload, dict):
        raise ConfigurationError("Target credential payload must be a JSON object")
    try:
        host = str(ipaddress.ip_address(target.strip()))
    except ValueError:
        raise ConfigurationError("Target must be a literal IP address") from None
    if purpose not in {"bmc", "os"}:
        raise ConfigurationError("Purpose must be bmc or os")
    if transport is None:
        transports: tuple[str, ...] = ("ssh", "redfish") if purpose == "bmc" else ("ssh",)
    elif transport == "all":
        transports = ("ssh", "redfish") if purpose == "bmc" else ("ssh",)
    elif transport in {"ssh", "redfish"}:
        transports = (transport,)
    else:
        raise ConfigurationError("Transport must be ssh, redfish, or all")

    store, status, config, source_text = _open_store(source_path)
    records = config["credentials"]
    targets = config["targets"]

    raw_user = payload.get("user")
    user = "" if raw_user is None else _validate_secret_field(raw_user, "user").strip()
    password = _validate_secret_field(payload.get("password", ""), "password")
    identity_file = _validate_secret_field(payload.get("identity_file", ""), "identity_file")

    inherited_default_user = False
    if not user:
        default_user = _default_user_for_purpose(config, purpose, transports)
        if not default_user:
            raise DefaultUserMissingError(
                f"No configured default {purpose} username is available to pair with a password-only override"
            )
        user = default_user
        inherited_default_user = True

    if not password and not (identity_file and "ssh" in transports):
        raise ConfigurationError("Target credentials require password or SSH identity_file")

    record: dict[str, str] = {"user": user, "password": password}
    if identity_file:
        record["identity_file"] = identity_file

    address = next(
        (key for key in targets if str(ipaddress.ip_address(key.strip())) == host),
        host,
    )
    preferred_name = f"{purpose}-{host}"
    record_name = _upsert_record(records, preferred_name, record)
    purpose_refs = targets.setdefault(address, {}).setdefault(purpose, {})
    for item in transports:
        purpose_refs[item] = record_name

    associated_os: str | None = None
    if os_ip is not None:
        if purpose != "bmc":
            raise ConfigurationError("OS association is only valid when saving a BMC target")
        if not confirm_same_device:
            raise ConfigurationError("Associating an OS IP requires --confirm-same-device")
        try:
            os_host = str(ipaddress.ip_address(os_ip.strip()))
        except ValueError:
            raise ConfigurationError("OS address must be a literal IP address") from None
        if host == os_host:
            raise ConfigurationError("BMC and OS addresses must differ")
        if replace_existing != (expected_os_ip is not None):
            raise ConfigurationError("Replacement requires the confirmed old OS IP")
        normalized_expected = None
        if expected_os_ip is not None:
            try:
                normalized_expected = str(ipaddress.ip_address(expected_os_ip.strip()))
            except ValueError:
                raise ConfigurationError("The old OS address must be a literal IP") from None
        associations = device_associations(config)
        if replace_existing and host not in associations:
            raise ConfigurationConflict("The confirmed old association is no longer present")
        if host in associations:
            if replace_existing and associations[host] != normalized_expected:
                raise ExistingAssociationConflict(associations[host])
            if associations[host] != os_host and not replace_existing:
                raise ExistingAssociationConflict(associations[host])
        device_key = next(
            (key for key in config.get("devices", {}) if str(ipaddress.ip_address(key)) == host),
            host,
        )
        config.setdefault("devices", {})[device_key] = {"os_ip": os_host}
        associated_os = os_host

    committed = store.save_and_activate(
        config,
        expected_revision=status["revision"],
        expected_active_revision=status["active_revision"],
        expected_source_text=source_text,
    )
    result: dict[str, object] = {
        "saved": True,
        "scope": "target",
        "target": host,
        "purpose": purpose,
        "transports": list(transports),
        "inherited_default_user": inherited_default_user,
        "revision": committed["active_revision"],
    }
    if associated_os is not None:
        result["associated_os_ip"] = associated_os
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scope", choices=("defaults", "target"), required=True)
    parser.add_argument("--from-stdin", action="store_true", required=True)
    parser.add_argument("--target")
    parser.add_argument("--purpose", choices=("bmc", "os"))
    parser.add_argument("--transport", choices=("ssh", "redfish", "all"))
    parser.add_argument("--os-ip")
    parser.add_argument("--confirm-same-device", action="store_true")
    parser.add_argument("--replace-existing", action="store_true")
    parser.add_argument("--expected-os-ip")
    parser.add_argument("--source", type=Path)
    args = parser.parse_args(argv)

    try:
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
        if args.scope == "defaults":
            result = save_default_credentials(payload=payload, source_path=args.source)
        else:
            if not args.target or not args.purpose:
                raise ConfigurationError("--target and --purpose are required for --scope target")
            result = save_target_credentials(
                target=args.target,
                purpose=args.purpose,
                transport=args.transport,
                payload=payload,
                os_ip=args.os_ip,
                confirm_same_device=args.confirm_same_device,
                replace_existing=args.replace_existing,
                expected_os_ip=args.expected_os_ip,
                source_path=args.source,
            )
    except DefaultUserMissingError:
        result = {"saved": False, "code": "default_user_missing"}
    except ExistingAssociationConflict as conflict:
        result = {
            "saved": False,
            "code": "association_conflict",
            "existing_os_ip": conflict.existing_os_ip,
        }
    except ConfigurationConflict:
        result = {"saved": False, "code": "configuration_conflict"}
    except CredentialConfigurationError as error:
        result = {"saved": False, "code": error.code}
    except CredentialFileError:
        result = {"saved": False, "code": "configuration_invalid"}
    except (ConfigurationError, ValueError, TypeError):
        result = {"saved": False, "code": "configuration_invalid"}
    except Exception:
        result = {"saved": False, "code": "local_operation_failed"}

    print(json.dumps(result, ensure_ascii=True))
    return 0 if result.get("saved") else 2


if __name__ == "__main__":
    raise SystemExit(main())
