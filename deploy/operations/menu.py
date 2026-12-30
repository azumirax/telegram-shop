"""Independent private host console. No arbitrary commands, paths, projects or shell."""

import json
import os
import re
import resource
from collections.abc import Callable
from typing import Any

from . import credentials
from .display import BOT, MODES, OWNER_ONLY, choose, say, screen, select
from .host import ACTIONS, LEVELS, SERVICES, WINDOWS, Host, Unavailable, overview
from .secure import audit, change, hidden, locked

PROVIDERS = {
    "sms": "SMS",
    "gateway": "Payment gateway",
    "stars": "Test Stars",
    "premium": "Test Premium",
    "gift": "Test gifts",
    "boost": "Test boosts",
    "reaction": "Test reactions",
}
KEYS = {
    "api_key": "API key",
    "return_secret": "Return secret",
    "webhook_secret": "Webhook secret",
}
PRODUCTS = {"stars": "Stars", "premium": "Premium"}
FUNDING = {
    "disabled": "Off. Check the service and top-up methods in the panel.",
    "template": "Choose an approved SMS template in the panel.",
    "api_key": "Missing API key. Use Settings.",
    "test": "No successful current check. Review the provider in the panel.",
    "throttled": "Provider busy. Wait before checking again.",
    "card": "Check the receiving card in the panel.",
    "merchant": "Check the production merchant in the panel.",
    "webhook": "Missing webhook secret. Use Settings.",
    "return_key": "Missing return secret. Use Settings.",
    "https": "Check the HTTPS callback and return addresses.",
    "limits": "Check deposit amounts and user limits in the panel.",
    "method": "Check card transfer or gateway settings first.",
}
ISSUES = {
    "broker": "Broker offline. Check the broker service.",
    "session": "Fragment session missing or expired. Check the session monitor.",
    "signer": "Signer not ready. Check its private service.",
    "wallet": "Supply wallet unverified. Check the wallet service.",
    "inventory": "Supply not confirmed. Check available TON and cost.",
    "rate": "No fresh TON rate. Check the rate source.",
    "recipient": "Recipient check unavailable. Check the identity source.",
    "policy": "Check sales limits, prices and profit in the panel.",
    "production": "Real sales blocked. Check deployment approval.",
    "data_key": "Data key missing. Check private settings.",
    "quarantine": "Recovery active. Reconcile the restored data first.",
    "phone": "Check phone verification and limits in the panel.",
    "deposit": "No valid payment method. Check wallet top-ups.",
    "unchecked": "Choose Check readiness to see what is missing.",
    "disabled": "Disabled. Check the product settings in the panel.",
    "changed": "Settings changed. Check the latest version and try again.",
    "settings": "Open Settings and finish the interrupted change.",
    "market": "Stop market services first using their private controls.",
    "fee_cap": "Set the network fee limit in Settings.",
    "fee_toman": "Network cost exceeds the product fee limit. Check the panel.",
    "paused": "Policy paused. Estimates only. Check sales in the panel.",
    "limit": "Check the product and spending limits.",
    "price": "Price unavailable. Check the session and product.",
    "swapwallet": "No fresh toman rate from Swap Wallet. Check access.",
    "omniston": "No current TON quote from Omniston. Check access.",
    "retry": "Rate check paused. Wait a minute.",
    "offline": "TON Center is offline. Check the connection.",
    "limited": "TON Center limited requests. Wait before checking again.",
    "stale": "Wallet data is old. Check TON Center later.",
    "response": "Wallet data is incomplete. Check TON Center.",
    "pending": "Review pending orders before stopping supply.",
    "already": "Service already exists. Check Status before starting it.",
    "inactive": "Service is not running. Check Status first.",
    "dependencies": "Start healthy dependencies first. See Help.",
    "dependents": "Stop dependent services first. See Help.",
    "stop_sales": "Use Sales & orders to stop sales first.",
}
UNKNOWN = "Result unknown. Check Status and Logs before trying again."


def issue(code: object) -> None:
    message = ISSUES.get(code, UNKNOWN) if isinstance(code, str) else UNKNOWN
    say(message, "danger" if message == UNKNOWN else "warn")


def count(data: dict[str, Any], name: str) -> int:
    value = data[name]
    if type(value) is not int or not 0 <= value < 2**63:
        raise Unavailable
    return value


def show(data: dict[str, Any], *, readiness: bool = True) -> list[str]:
    schema = str(data["schema"])
    if not re.fullmatch("[0-9]{4}", schema):
        schema = "Unknown"
    say(f"Data version {schema}   Sales version {count(data, 'revision')}")
    say(f"Sales mode - {MODES[data['mode']]}", "warn")
    grant = "Yes" if data["grant_manager"] is True else "No"
    say(f"Manager test access {grant}   Limited users {count(data, 'audience_count')}")
    say(f"Queue {count(data, 'queued')} waiting, {count(data, 'pending')} to check")
    if data["quarantine"]:
        issue("quarantine")
    if not readiness:
        return []
    for name, label in (
        ("phone", "SMS verification"),
        ("card", "Card transfer"),
        ("gateway", "Gateway"),
        ("deposit", "Top-up"),
    ):
        if name in data.get("checks", {}):
            configured = data["checks"][name] is True
            say(
                label + (" - Configured" if configured else " - Check settings"),
                "ok" if configured else "warn",
            )
            for code in data.get("blockers", {}).get(name, []):
                if code == "environment":
                    say(
                        "SMS is off on this host. Check server settings."
                        if name == "phone"
                        else "Production gateway not selected. Check the panel.",
                        "warn",
                    )
                else:
                    say(
                        FUNDING.get(code, UNKNOWN)
                        if isinstance(code, str)
                        else UNKNOWN,
                        "warn",
                    )
    reasons = data.get("reasons")
    if not isinstance(reasons, list):
        raise Unavailable
    for code in reasons:
        issue(code)
    products = data.get("products", {})
    available = []
    for key, product in PRODUCTS.items():
        errors = products.get(key)
        if (
            errors == []
            and not reasons
            and data["ready"] is True
            and not data["quarantine"]
        ):
            say(product + " - Ready", "ok")
            available.append(key)
        elif isinstance(errors, list) and errors:
            say(product + " - Not ready", "danger")
            for code in errors:
                issue(code)
        else:
            say(product + " - Not confirmed", "warn")
    return available


def supply(host: Host) -> None:
    """Only fixed fields and numeric values from the private read-only probe."""
    host.require_owner()
    say("Checking supply. No order or payment. Please wait.", "hint")
    record = host.market_inspect()
    for name, label in (
        ("session", "Session"),
        ("signer", "Signer check"),
        ("wallet", "Mainnet wallet"),
        ("rate", "TON rate"),
        ("policy", "Limits"),
        ("fee_cap", "Fee limit"),
    ):
        if record.get(name) is True:
            say(label + " - OK", "ok")
        else:
            reason = record.get(name + "_issue")
            if name == "wallet" and reason == "changed":
                say("Wallet mismatch. Keep sales off and check the signer.", "danger")
            else:
                issue(reason or name)
    if record.get("signing") is False:
        say("Signing off.", "warn")
    elif record.get("signing") is True:
        say("Signing enabled.", "danger")
    else:
        say("Signing status unknown.", "warn")
    rate = str(record.get("rate_toman"))
    if record.get("rate") is True and re.fullmatch(
        r"[0-9]{1,18}(?:\.[0-9]{1,18})?", rate
    ):
        from datetime import UTC, datetime

        stamp = datetime.fromtimestamp(count(record, "rate_at"), UTC)
        say(f"{rate} toman per TON at {stamp:%Y-%m-%d %H:%M UTC}")
    for name, label in (
        ("balance_nano", "On chain"),
        ("stock_nano", "On record"),
        ("free_nano", "Free"),
        ("held_nano", "Held"),
        ("reserve_nano", "Keep"),
        ("low_nano", "Low alert"),
        ("auto_nano", "Auto limit"),
        ("order_nano", "Order limit"),
        ("remaining_nano", "Available under limits"),
        ("fee_cap_nano", "Network fee limit"),
    ):
        if record.get(name) is not None:
            whole, part = divmod(count(record, name), 10**9)
            say(f"{label} {whole}.{part:09d} TON")
    say(f"Recorded cost {count(record, 'cost_toman')} toman")
    if record.get("low") is True:
        say("Low supply. Check the inventory.", "warn")
    for key, name in (
        ("stars", "Stars"),
        ("premium_3", "Premium 3 months"),
        ("premium_6", "Premium 6 months"),
        ("premium_12", "Premium 12 months"),
    ):
        row = record[key]
        if key == "stars":
            name += " " + str(count(row, "units"))
        say(name, "section")
        if row.get("price_nano") is not None:
            say(f"Price {count(row, 'price_nano')} nanoton")
        else:
            say("No confirmed price.", "warn")
        if row.get("sale_toman") is not None:
            say(f"Estimate {count(row, 'sale_toman')} toman")
        for code in row["issues"]:
            if code == "policy" and record.get("policy") is False:
                continue
            if code not in ("session", "signer", "wallet", "rate", "paused", "fee_cap"):
                issue(code)
    say("Use Settings to check an approved recipient. Sales permissions are separate.")


def sales(host: Host) -> None:
    current = host.rpc("sales_admin", {"action": "control"})
    show(current, readiness=False)
    actions = {"status": "Check readiness"}
    if host.owner and not current["quarantine"]:
        actions.update(
            {
                "stopped": "Stop sales",
                "test": "Test only / manager access",
                "limited": "Real sales - limited",
                "public": "Real sales - public",
            }
        )
    elif host.owner:
        actions["restore"] = "End recovery with sales stopped"
    if host.market and host.owner and not current["quarantine"]:
        actions["supply"] = "Check supply and all prices"
    mode = choose("Sales & orders", actions)
    if mode == "supply":
        supply(host)
        return
    if mode == "status":
        show(host.rpc("sales_admin", {"action": "status"}))
        return
    host.require_owner()
    if mode == "restore":
        from .backup import finish_restore

        finish_restore(host, count(current, "revision"))
        return
    audience: list[int] = []
    manager = False
    target: dict[str, Any] = {}
    message = "Existing orders stay in their original mode."
    if mode == "test":
        manager = (
            choose(
                "Manager test access",
                {"no": "Remove or keep off", "yes": "Allow the configured manager"},
            )
            == "yes"
        )
        message += " Manager test access will turn " + ("on." if manager else "off.")
    elif mode in ("limited", "public"):
        ready = host.rpc("sales_admin", {"action": "status"})
        available = show(ready)
        if not available:
            return
        if ready["revision"] != current["revision"]:
            raise Unavailable("changed")
        target = {
            "products": available,
            "policy_revision": count(ready, "policy_revision"),
        }
        message += (
            " Accept real payments. Ready now - "
            + ", ".join(PRODUCTS[key] for key in available)
            + "."
        )
        if mode == "limited":
            ids = hidden(
                "Enter allowed IDs with spaces. This replaces the list."
            ).split()
            if not 1 <= len(ids) <= 100 or not all(
                re.fullmatch("[1-9][0-9]{0,15}", x) and int(x) < 2**52 for x in ids
            ):
                raise ValueError
            audience = [int(x) for x in ids]
            if (
                len(set(audience)) != len(ids)
                or hidden("Repeat the same list.").split() != ids
            ):
                raise ValueError
            message += f" Only the {len(ids)} listed accounts can buy."
        else:
            message += " All eligible customers can buy."
    operation = "sales_" + mode + ("_grant" if manager else "")
    with change(host.state, operation, actions[mode] + ". " + message):
        result = host.rpc(
            "sales_admin",
            {
                "action": "set",
                "mode": mode,
                "audience": audience,
                "grant_manager": manager,
                "confirmed": True,
                "revision": current["revision"],
                **target,
            },
        )
        show(result, readiness=result.get("ok") is not True)
        if result.get("ok") is not True or result["mode"] != mode:
            raise Unavailable
        say("Sales settings saved. Check the queue.", "ok")


def provider(host: Host) -> None:
    host.require_owner()
    name = choose("Choose a service", PROVIDERS)
    field = "api_key"
    environment = None
    if name == "gateway":
        environment = choose(
            "Use the mode set in the panel",
            {"sandbox": "Test", "production": "Production"},
        )
        field = choose("Choose a key", KEYS)
    target = {"service": name, "field": field, "environment": environment}
    status = host.rpc("ops_private", {"action": "status", **target})
    version = count(status, "revision")
    say(
        f"Version {version} - Key {'saved' if status['configured'] else 'missing'} - Service {'on' if status['enabled'] else 'off'}"
    )
    actions = {"replace": "Add or replace"}
    if status["configured"]:
        actions["revoke"] = "Revoke"
    action = choose("Change key", actions)
    data: dict[str, Any] = {
        **target,
        "action": action,
        "confirmed": True,
        "revision": version,
    }
    if action == "replace":
        value = hidden("Enter the new value.")
        if not value or hidden("Repeat the new value.") != value:
            raise ValueError
        data["value"] = value
    title = " ".join(
        x for x in (actions[action], PROVIDERS[name], environment, KEYS[field]) if x
    )
    with change(
        host.state,
        "_".join([name, environment or "private", action, field]),
        title
        + ". This turns the service off and clears its test. Existing orders stay on file.",
    ):
        new = host.rpc("ops_private", data)
        if (
            count(new, "revision") != version + 1
            or new["enabled"]
            or new["configured"] != (action == "replace")
        ):
            raise Unavailable
        say(
            f"Version {version + 1} saved. Check settings and test the service in the panel before enabling it.",
            "ok",
        )


def environment(host: Host) -> None:
    host.require_owner()
    if (host.state / "pending").exists():
        with change(
            host.state,
            "resume_settings",
            "The last change stopped early. Apply the saved settings to the service again.",
        ):
            credentials.resume(host)
        say("Settings match. Check service status.", "ok")
        return
    if host.retained_env and not host.market:
        say(
            "The previous installation owns these settings. Arrange a private migration first.",
            "warn",
        )
        return
    raw, values = credentials.read(host.settings_file)
    names = {
        k: v
        for k, v in credentials.LABELS.items()
        if (host.market or not k.startswith("MARKET_"))
        and (not host.retained_env or k.startswith("MARKET_"))
    }
    labels = {
        k: v + (" - Set" if values.get(k, "") not in ("", "0") else " - Empty")
        for k, v in names.items()
    }
    labels["restore"] = "Restore previous setting"
    key = choose(
        "Private settings - Version " + str(credentials.revision(host)), labels
    )
    value = ""
    if key == "restore":
        key = credentials.rollback_key(host)
        if key not in names:
            say("No previous setting found.", "warn")
            return
        action = "restore"
        title = "Restore previous setting"
    else:
        if key in credentials.BOOTSTRAP and values.get(key, "") not in ("", "0"):
            say(
                "Changing this can block access to existing data. Arrange a secure migration.",
                "danger",
            )
            return
        actions = {"replace": "Add or replace"}
        if key in credentials.REVOCABLE and values.get(key):
            actions["revoke"] = "Revoke locally"
        action = choose(names[key], actions)
        title = actions[action]
        if action == "replace":
            if key.endswith("_HASH"):
                say("Use 14 to 128 characters. Only a hash is saved.")
            elif key.endswith(("_PASSWORD", "_SECRET", "_KEY")):
                say(
                    "Use 64 random digits or letters a-f from a trusted source. Keep a separate recovery copy."
                )
            value = hidden("Enter the new value.")
            if not value or value != hidden("Repeat the new value."):
                raise ValueError
    if key.startswith("MARKET_") and key in credentials.DATABASE:
        title += {
            "replace": " and enable database login",
            "revoke": " and disable database login",
            "restore": " and restore database login",
        }[action]
    with change(
        host.state,
        action + "_" + key.lower(),
        title
        + " - "
        + names[key]
        + ". Stop all apps using it first. The old value may stop working.",
    ):
        credentials.save(
            host,
            raw,
            key,
            value,
            revoke=action == "revoke",
            restore=action == "restore",
        )
        say(
            f"Version {credentials.revision(host)} saved. Start and check services in order. See Help.",
            "ok",
        )


DEVICES = {
    "status": "Check device",
    "init": "Prepare empty device storage",
    "activate": "Register owner device",
    "revoke": "Revoke device and sessions",
}


def device(host: Host) -> None:
    host.require_owner()
    action = choose("Owner device", DEVICES)
    if action == "status":
        host.device_action(action)
    else:
        with change(
            host.state,
            "device_" + action,
            DEVICES[action] + ". Continue only on a trusted device.",
        ):
            host.device_action(action)


def settings(host: Host) -> None:
    host.require_owner()
    actions = {
        "provider": "Service keys and webhooks",
        "env": "Tokens, logins and database",
        "vault": "Vault and session help",
    }
    if host.device:
        actions["device"] = "Owner device"
    if host.market:
        actions["session"] = "Customer Fragment session"
    choice = choose("Settings", actions)
    if choice == "session":
        actions = {
            "login": "Connect the customer account",
            "check": "Check this session",
            "refresh": "Refresh this session",
            "inspect-user": "Check an approved recipient",
            "revoke": "Revoke this customer session",
        }
        key = choose("Customer Fragment session", actions)
        with change(
            host.state,
            "session_" + key,
            actions[key] + ". Use a private screen. No payment.",
        ):
            host.session(key)
        return
    if choice == "vault":
        say(
            "Use the separate vault and session tools with approval.\n"
            "deploy/fragment_signer/KEY_VAULT.md\n"
            "deploy/fragment_live/README.md\n"
            "docs/FRAGMENT_MARKET.md\n"
            "This menu cannot open the wallet or signer."
        )
        return
    {"provider": provider, "env": environment, "device": device}[choice](host)


def service(host: Host) -> None:
    host.require_owner()
    print(screen().services(host.snapshot()))
    key = select(BOT)
    if key == "0":
        raise InterruptedError
    if key == "4":
        name = choose(
            "Other services",
            {s: SERVICES[s] for s in host.services if s != "bot"}
            | ({"signer": "Customer signer"} if host.market else {}),
        )
        if name == "signer":
            action = choose("Customer signer", ACTIONS)
            with change(
                host.state,
                action + "_signer",
                ACTIONS[action]
                + " customer signer. Start and stop also change startup at boot.",
            ):
                host.signer(action)
            say("Signer action complete. Check Status.", "ok")
            return
        action = choose(SERVICES[name], ACTIONS)
    else:
        name = "bot"
        action = {"1": "start", "2": "stop", "3": "restart"}[key]
    refresh = (
        action == "start"
        and name not in ("postgres", "redis")
        and not (name == "panel-proxy" and host.retained_env)
    )
    summary = ACTIONS[action] + " " + SERVICES[name] + "."
    if refresh:
        summary += " Apply current settings with the installed image."
    elif action != "start":
        summary += " Service will be interrupted. Allow up to 90 seconds to stop."
    with change(host.state, action + "_" + name, summary):
        host.operate(name, action, recreate=refresh)
        say(
            SERVICES[name]
            + (" stopped." if action == "stop" else " running.")
            + " Check Status and Logs.",
            "ok",
        )


def logs(host: Host) -> None:
    service = choose("Logs", {s: SERVICES[s] for s in host.services})
    if service.startswith("market-"):
        say("Raw logs are off for privacy. Check Status and Sales & orders.", "hint")
        return
    level = choose("Show", LEVELS)
    window = choose("Time range", WINDOWS)
    follow = (
        choose("View", {"tail": "Recent events", "live": "Live until Ctrl+C"}) == "live"
    )
    say("UTC - Safe summaries from the last 150 lines per check.")
    found = False
    for event in host.events(service, window, level, follow=follow):
        found = True
        say(
            event,
            "danger"
            if "Error -" in event
            else "warn"
            if "Warning -" in event
            else "hint",
        )
    if not found:
        say("No matching events. Check Status for service health.")


def history(host: Host) -> None:
    from .backup import LABELS

    labels = {
        "terminal": "Server menu",
        "resume_settings": "Finish settings change",
        "restore_stopped": "End recovery",
        "sales_test_grant": "Test with manager",
        "backup_timer": "Backup timer",
        **{"backup_" + key: label for key, label in LABELS.items()},
        **{"sales_" + key: "Sales - " + label for key, label in MODES.items()},
        **{"device_" + key: label for key, label in DEVICES.items()},
    }
    for task in ("login", "refresh", "inspect-user", "check", "revoke"):
        labels["session_" + task] = "Customer session - " + task
    for action, verb in ACTIONS.items():
        labels[action + "_signer"] = verb + " customer signer"
        for name, service in SERVICES.items():
            labels[action + "_" + name] = verb + " " + service
    for action in ("replace", "revoke", "restore"):
        for name, label in credentials.LABELS.items():
            labels[action + "_" + name.lower()] = action.title() + " " + label
        for provider, title in PROVIDERS.items():
            for env in ("private", "production", "sandbox"):
                for key, field in KEYS.items():
                    labels[f"{provider}_{env}_{action}_{key}"] = (
                        f"{action.title()} {title} {env} {field}"
                    )
    results = {
        "opened": "Opened",
        "setup": "Setup",
        "maintenance": "Maintenance",
        "repair": "Repair",
        "security": "Security",
        "ok": "Done",
        "scheduled": "Scheduled",
        "cancelled": "Cancelled",
        "unconfirmed": "Check result",
    }
    with (host.state / "events").open("rb") as stream:
        stream.seek(max(0, os.fstat(stream.fileno()).st_size - 65536))
        rows = stream.readlines()[-40:]
    say("UTC / Local user / Change / Result")
    for raw in rows:
        try:
            row = json.loads(raw)
            if re.fullmatch(
                r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}[+]00:00",
                row["at"],
            ):
                action, result = labels[row["action"]], results[row["result"]]
                say(
                    f"{row['at'][:19]}  {count(row, 'actor')}  {action}  {result}",
                    "warn" if result == "Check result" else "",
                )
        except (KeyError, TypeError, ValueError, Unavailable):
            continue


def backup_menu(host: Host) -> None:
    host.require_owner()
    from .backup import menu

    menu(host.root, host.project, host.compose, host.state)


def dashboard(host: Host) -> None:
    from .backup import status

    overview(host)
    say(status(host.state))
    show(host.rpc("sales_admin", {"action": "control"}), readiness=False)


def help_page(host: Host) -> None:
    if not host.owner:
        say(
            "Open Status and Logs. Check Sales & orders for the queue. Ask the owner to make changes."
        )
        return
    say("""Help - deploy/operations/README.md
1. Open Status and Logs. Check versions, memory and disk space.
2. Before maintenance, stop sales and verify a backup.
3. Stop bot and proxy before the API. Stop database and cache last.
4. Start database and cache first. Check the API, then proxy and bot.
5. Queue stuck? Check dependencies and run only 1 bot.
6. Unknown result? Check the original order in the panel. Never repeat payment or refund.
Use the panel for everyday settings.
Recovery - deploy/operations/BACKUP.md""")
    if host.market:
        say(
            "Start signer, authority, then broker. Stop in reverse order. Check Sales & orders for problems."
        )


def console(host: Host) -> None:
    routes: dict[str, Callable[[Host], None]] = {
        "1": dashboard,
        "2": service,
        "3": sales,
        "4": logs,
        "5": settings,
        "6": backup_menu,
        "7": history,
        "8": help_page,
    }
    if not host.owner:
        for key in OWNER_ONLY:
            del routes[key]
    audit(host.state, "terminal", "opened")
    while True:
        try:
            print("\n" + screen().home(host.owner, host.snapshot()))
            key = select(routes, refresh=True)
            if key == "0":
                return
            if key == "R":
                continue
        except (KeyboardInterrupt, EOFError):
            return
        try:
            routes[key](host)
            if key == "6":
                continue
        except InterruptedError:
            continue
        except BlockingIOError:
            say("Another task is running. Check again when it ends.", "warn")
        except (KeyboardInterrupt, EOFError):
            say("Stopped. Check the result in History.", "warn")
        except PermissionError:
            say("Access blocked. Check your role and security settings.", "danger")
        except Unavailable as exc:
            issue(exc.args[0] if exc.args else None)
        except ValueError:
            say("Could not confirm. Check the input and current settings.", "danger")
        except Exception:  # noqa: BLE001 - suppress all subprocess and credential data
            say(UNKNOWN, "danger")
        print(screen().key("0"), "Back")
        try:
            select(())
        except (KeyboardInterrupt, EOFError):
            return


def main(*, timer: bool = False) -> int:
    os.umask(0o077)
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    try:
        host = Host.installed(timer=timer)
        if timer:
            from .backup import tick

            with locked(host.state):
                tick(host.root, host.project, host.compose, host.state)
        else:
            console(host)
    except BlockingIOError:
        return 0 if timer else 1
    except (Exception, KeyboardInterrupt):  # noqa: BLE001 - never reveal launch failures
        say(
            "Backup failed. Check History and disk space."
            if timer
            else "Cannot open menu. Check installation, file ownership and access.",
            "danger",
        )
        return 1
    return 0
