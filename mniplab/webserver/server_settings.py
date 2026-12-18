"""The Settings Store: the Limits an Instructor changed in Server settings.

Under ``serve`` the Instructor tunes six Limits from the page while the
class runs.  What they changed is kept in ``settings.json`` beside the
Assignments file and ``.env``, holding only the Limits overridden, so the
server comes back up with them.  Each Limit resolves in this order: a value
in the server's environment, then the Settings Store, then ``.env``, then
the default — whoever starts the server can still pin a Limit from outside.
The Uplink address, the one setting that is not a Limit, resolves the same
way, and unlike a Limit it cannot change while a Cross-connect holds an Uplink.

A Lab script run with ``--enable-web`` never opens a store: it reads no
``settings.json`` and offers no Server settings.
"""

import json
import os
import warnings
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from pydantic import ValidationError

from mniplab.crossconnect import uplink as cross_connect_uplink
from mniplab.logging import get_logger
from mniplab.runner import set_by_env_file
from .config import (
    PING_INTERVAL_REFUSAL,
    RECONNECT_BUDGET_REFUSAL,
    RELOADS_PER_MINUTE,
    Settings,
    normal_uplink_address,
)
from .private_file import write_private_json

logger = get_logger(__name__)

#: The Settings Store's file name, beside the Assignments file.
SETTINGS_FILE = "settings.json"

#: The Uplink address's setting name, and the key it is kept under in the store. Empty in the store means unset.
UPLINK_ADDRESS = "uplink_address"


@dataclass(frozen=True)
class Limit:
    """One number the Instructor may change in Server settings.

    Attributes:
        name: The setting it overrides.
        label: What the dialog calls it, used in refusals.
        minimum: The smallest value a save accepts.
        maximum: The largest value a save accepts.
        multi_only: Shown and accepted in Multi-Lab Mode only.
    """

    name: str
    label: str
    minimum: int
    maximum: int
    multi_only: bool = False


#: The largest server-wide Terminal cap a save accepts; the Terminal output
#: pool is sized for it, so the cap can be raised while the server runs.
MOST_TERMINALS_ON_THE_SERVER = 1000

#: The six Limits, in the dialog's order.  Timeouts are in seconds and at
#: least a minute, so a typo cannot end every Terminal or Session at once.
LIMITS = (
    Limit("terminal_per_session_cap", "Terminals per Session", 1, 100),
    Limit("terminal_global_cap", "Terminals on the whole server", 1, MOST_TERMINALS_ON_THE_SERVER),
    Limit("terminal_idle_timeout", "Idle Terminal timeout", 60, 86400),
    Limit("session_idle_timeout", "Idle Session timeout", 60, 604800),
    # 0 is the setting's own "no cap", its default, so it stays reachable.
    Limit("session_per_user_cap", "Sessions per login", 0, 100),
    Limit("lab_cap", "Labs alive at once", 1, 32, multi_only=True),
)


def _pinned_by_environment(name: str) -> bool:
    """Whether a setting's variable is in the server process's environment.

    Any spelling the setting is read under counts, older ones included.
    Upper-cased on both sides, as the settings model reads names.  A value
    ``serve`` copied in from ``.env`` is not a shell export and pins nothing.

    Args:
        name: The setting's name.

    Returns:
        True when a shell export sets it, so the store must not.
    """
    current = f"MNIPLAB_{name}".upper()
    names = {current, *Settings.renamed_env_names().get(current, ())}
    return any(key.upper() in names and not set_by_env_file(key) for key in os.environ)


class LimitRefused(ValueError):
    """A save refused, naming the field the dialog shows.

    Attributes:
        field: The Limit whose value was refused.
    """

    def __init__(self, field: str, message: str) -> None:
        """Refuse a save over one field.

        Args:
            field: The Limit whose value was refused.
            message: Why, in the dialog's words.
        """
        super().__init__(message)
        self.field = field


class SettingsStore:
    """The Limits and the Uplink address changed from the page, and the live settings they apply to.

    Attributes:
        path: The ``settings.json`` file the store is kept in.
        live: The server's settings object, changed in place on a save.
        started_uplink: The Uplink address the server started with, without the
            store: from the environment or ``.env``, or None. Clearing the address
            returns to it.
        uplink_holders: Returns the names of the Cross-connects that hold an
            Uplink, which block a change of the Uplink address; None when none can.
    """

    def __init__(self, path: str, live: Settings,
                 uplink_holders: Optional[Callable[[], List[str]]] = None) -> None:
        """Open the store at ``path`` over the server's live settings.

        Args:
            path: The Settings Store file.
            live: The settings object every consumer reads.
            uplink_holders: Returns the Cross-connects that hold an Uplink, for
                the refusal that names them; None when there are none to name.
        """
        self.path = path
        self.live = live
        self.uplink_holders = uplink_holders
        # What each Limit reads without the store: environment, .env, default.
        self.started_with = {limit.name: getattr(live, limit.name) for limit in LIMITS}
        self.started_uplink = live.uplink_address

    def limits(self) -> List[Limit]:
        """The Limits offered in the server's Lab mode."""
        multi = self.live.lab_mode == "multi"
        return [limit for limit in LIMITS if multi or not limit.multi_only]

    def describe(self) -> Dict[str, Any]:
        """Each offered Limit with its current value and bounds, and the Uplink address with its pin and this server's addresses.

        Returns:
            ``limits``: each offered Limit for the dialog. ``uplink_address``:
            its ``value`` (None when unset), whether the environment ``pinned``
            it, and this server's global ``addresses``, offered as a hint only.
        """
        return {
            "limits": [
                {
                    "name": limit.name,
                    "value": getattr(self.live, limit.name),
                    "started_with": self.started_with[limit.name],
                    "pinned": _pinned_by_environment(limit.name),
                    "min": limit.minimum,
                    "max": limit.maximum,
                }
                for limit in self.limits()
            ],
            UPLINK_ADDRESS: {
                "value": self.live.uplink_address,
                "pinned": _pinned_by_environment(UPLINK_ADDRESS),
                "addresses": cross_connect_uplink.server_addresses(),
            },
        }

    def load(self) -> None:
        """Apply the stored Limits to the live settings, as ``serve`` starts.

        A Limit set in the server's environment keeps that value: the
        environment wins over the store.  A stored value out of its bounds
        is ignored, and a set the validators reject is ignored whole, each
        with a warning, so a hand-edited file cannot stop the server.
        """
        try:
            stored = self._read()
        except (OSError, ValueError) as exc:
            logger.warning(f"Settings Store {self.path} unreadable, using none of it: {exc}")
            return
        self._load_uplink_address(stored)
        wanted: Dict[str, int] = {}
        for limit in LIMITS:
            value = stored.get(limit.name)
            if value is None or _pinned_by_environment(limit.name):
                continue
            if isinstance(value, bool) or not isinstance(value, int) \
                    or not limit.minimum <= value <= limit.maximum:
                logger.warning(f"Settings Store {self.path}: ignoring {limit.name}={value!r}")
                continue
            wanted[limit.name] = value
        try:
            self._validate(wanted)
        except LimitRefused as exc:
            logger.warning(f"Settings Store {self.path} not applied: {exc}")
            return
        for name, value in wanted.items():
            setattr(self.live, name, value)

    def _load_uplink_address(self, stored: Dict[str, Any]) -> None:
        """Apply the stored Uplink address, unless the environment pins it or the store holds none.

        A stored value that is not an IP address is ignored with a warning.

        Args:
            stored: What the store file holds.
        """
        if UPLINK_ADDRESS not in stored or _pinned_by_environment(UPLINK_ADDRESS):
            return
        try:
            address = normal_uplink_address(stored[UPLINK_ADDRESS])
        except ValueError:
            logger.warning(f"Settings Store {self.path}: ignoring {UPLINK_ADDRESS}={stored[UPLINK_ADDRESS]!r}")
            return
        if address is not None:
            self.live.uplink_address = address

    def save(self, changes: Dict[str, Any], by: str) -> None:
        """Change some Limits and the Uplink address, all or none, and apply them at once.

        A value equal to the Limit's current one changes nothing and is
        not stored, so the store holds only what the Instructor overrode.
        ``None`` clears a Limit: its key leaves the store and it reads as
        the value the server was started with.  A Limit the server's
        environment sets cannot be changed or cleared.

        The Uplink address is changed by the key ``uplink_address``, typed as
        text. Empty clears it as ``None`` clears a Limit: the saved value leaves
        the store, and the address falls back to ``.env``, then unset. It cannot
        change where the environment pins it, nor while a Cross-connect holds an
        Uplink.

        Args:
            changes: The new value of each Limit to change, by name, and the
                ``uplink_address`` when it is to change.
            by: The Instructor saving, for the log.

        Raises:
            LimitRefused: A value is refused; nothing is stored or applied.
            OSError: The store could not be written; nothing is applied.
        """
        changes = dict(changes)
        offered = {limit.name: limit for limit in self.limits()}
        stored = self._read()
        new_uplink: Optional[str] = self.live.uplink_address
        uplink_clears_store = False
        if UPLINK_ADDRESS in changes:
            new_uplink, uplink_clears_store = self._check_uplink_address(changes.pop(UPLINK_ADDRESS), stored)
        uplink_moves = new_uplink != self.live.uplink_address
        changed: Dict[str, int] = {}
        cleared: Set[str] = set()
        for name, value in changes.items():
            limit = offered.get(name)
            if limit is None:
                raise LimitRefused(name, f"{name} cannot be changed here.")
            if _pinned_by_environment(name) and value != getattr(self.live, name):
                raise LimitRefused(name, f"{limit.label} is set where the server was started.")
            if value is None:
                if name in stored or getattr(self.live, name) != self.started_with[name]:
                    changed[name] = self.started_with[name]
                    cleared.add(name)
                continue
            # bool is an int to Python, but true is no number of Terminals.
            if not isinstance(value, int) or isinstance(value, bool):
                raise LimitRefused(name, f"{limit.label} must be a whole number.")
            if not limit.minimum <= value <= limit.maximum:
                raise LimitRefused(
                    name,
                    f"{limit.label} must be between {limit.minimum} and {limit.maximum}.",
                )
            if value != getattr(self.live, name):
                changed[name] = value
        if not changed and not uplink_moves and not uplink_clears_store:
            return
        self._validate(changed)
        stored = {k: v for k, v in {**stored, **changed}.items() if k not in cleared}
        if uplink_clears_store:
            stored.pop(UPLINK_ADDRESS, None)
        elif uplink_moves:
            stored[UPLINK_ADDRESS] = new_uplink
        write_private_json(self.path, stored)
        for name, value in changed.items():
            old = getattr(self.live, name)
            setattr(self.live, name, value)
            logger.info(f"Server settings: {by} changed {name} from {old} to {value}")
        if uplink_moves:
            old_uplink = self.live.uplink_address
            self.live.uplink_address = new_uplink
            logger.info(f"Server settings: {by} changed {UPLINK_ADDRESS} from {old_uplink} to {new_uplink}")

    def _check_uplink_address(self, value: Any, stored: Dict[str, Any]) -> Tuple[Optional[str], bool]:
        """Check a would-be Uplink address, and say what it holds and whether the store drops its saved value.

        Empty clears the address to the one the server started with. Refusals
        apply only when the address would move, so clearing a value the store
        holds without moving the address is allowed.

        Args:
            value: The address the Instructor typed; empty clears it.
            stored: What the store file holds.

        Returns:
            The address the server will hold, in its normal form or None, and
            whether the store's saved value is dropped.

        Raises:
            LimitRefused: The value is not an IP address, the environment pins
                the field to another address, or a Cross-connect holds an Uplink
                and the address would move.
        """
        try:
            typed = normal_uplink_address(value)
        except ValueError as exc:
            raise LimitRefused(UPLINK_ADDRESS, "The Uplink address must be an IPv4 or IPv6 address.") from exc
        clearing = typed is None
        target = self.started_uplink if clearing else typed
        clears_store = clearing and (
            UPLINK_ADDRESS in stored or self.live.uplink_address != self.started_uplink
        )
        if target != self.live.uplink_address:
            if _pinned_by_environment(UPLINK_ADDRESS):
                raise LimitRefused(UPLINK_ADDRESS, "The Uplink address is set where the server was started.")
            holders = sorted(self.uplink_holders()) if self.uplink_holders is not None else []
            if holders:
                raise LimitRefused(
                    UPLINK_ADDRESS,
                    "The Uplink address cannot change while Cross-connects have Uplinks: "
                    f"{', '.join(holders)}. Their far ends were given the old address, "
                    "so remove those Uplinks first.",
                )
        return target, clears_store

    def _validate(self, changed: Dict[str, int]) -> None:
        """Run the settings' own cross-field validators on the would-be settings.

        Each change is added to the candidate in the dialog's order and the
        candidate validated after each, so the refusal names the first
        field whose value the validators reject.

        Args:
            changed: The Limits to change, by name.

        Raises:
            LimitRefused: The validators reject the settings with a change.
        """
        candidate = self.live.model_dump()
        for limit in LIMITS:
            if limit.name not in changed:
                continue
            candidate[limit.name] = changed[limit.name]
            try:
                with warnings.catch_warnings():
                    # The deprecated-name warning fired once, at start.
                    warnings.simplefilter("ignore", DeprecationWarning)
                    Settings.model_validate(candidate)
            except ValidationError as exc:
                error = exc.errors()[0]
                reason = str(error.get("ctx", {}).get("error", error["msg"]))
                raise LimitRefused(
                    limit.name, self._plain_reason(limit, reason, candidate)
                ) from exc

    @staticmethod
    def _plain_reason(limit: Limit, reason: str, candidate: Dict[str, Any]) -> str:
        """Put a validator's refusal in terms of the field the dialog shows.

        Args:
            limit: The Limit whose value the validators rejected.
            reason: The validator's own text, which may name hidden settings.
            candidate: The settings the validators were run on.

        Returns:
            A sentence naming only the Limit's label.
        """
        if reason.startswith(PING_INTERVAL_REFUSAL):
            return (
                f"{limit.label} must be at least {candidate['terminal_ping_interval'] + 1} "
                "seconds, so Terminals stay connected."
            )
        if reason.startswith(RECONNECT_BUDGET_REFUSAL):
            most = candidate["ws_rate_limit"] // RELOADS_PER_MINUTE
            return (
                f"{limit.label} must be at most {most}, so reloading the page "
                "does not lock a Learner out."
            )
        if any(name in reason for name in ("ws_", "terminal_ping", "activity_idle", "lab_builder")):
            return f"{limit.label} does not fit the server's other settings."
        return f"{limit.label}: {reason}"

    def _read(self) -> Dict[str, Any]:
        """The Limits the store file holds; a missing file holds none."""
        try:
            with open(self.path, encoding="utf-8") as f:
                data = json.load(f)
        except FileNotFoundError:
            return {}
        return data if isinstance(data, dict) else {}
