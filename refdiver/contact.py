"""The optional contact address for Crossref, and when to ask for it.

Crossref answers without an address, only more slowly, so refdiver never asks for
one at install time or at the first start. ``Contact`` is shared by everything that
looks papers up (scans, the watcher, the review page). It remembers whether
Crossref is turning down lookups that carry no address: only then does the page
show a request for one (``contact_ui``). A saved address goes into the config
file and is used from the next request on, without a restart.

The address is sent to Crossref only, and is never logged.
"""

from __future__ import annotations

import re
import threading
from pathlib import Path

# Printable ASCII without spaces, quotes, brackets or backslashes: the address goes into an
# HTTP header and a TOML string.
_ADDRESS = re.compile(r"""[^\s@'"()<>\\]+@[^\s@'"()<>\\]+""")
MAX_CHARS = 254


def valid_address(text: str) -> bool:
    """Whether ``text`` can be used as the contact address (a plain ``name@host``)."""
    return (len(text) <= MAX_CHARS and text.isascii() and text.isprintable()
            and _ADDRESS.fullmatch(text) is not None)


class Contact:
    """The contact address (``""`` when there is none) and whether to ask for one. Thread-safe."""

    def __init__(self, address: str = "", config_path: str | Path | None = None) -> None:
        self._lock = threading.Lock()
        self._address = address if valid_address(address) else ""
        self._config_path = Path(config_path) if config_path is not None else None
        self._refused = False
        self._dismissed = False

    @property
    def address(self) -> str:
        with self._lock:
            return self._address

    @property
    def wanted(self) -> bool:
        """True while Crossref refuses anonymous lookups and an address could be saved."""
        with self._lock:
            return (self._refused and not self._dismissed and not self._address
                    and self._config_path is not None)

    def anonymous_refused(self) -> None:
        """A lookup without an address was turned down (rate limit after every retry, or blocked)."""
        with self._lock:
            self._refused = True

    def anonymous_worked(self) -> None:
        """A lookup without an address was answered: there is no need for one."""
        with self._lock:
            self._refused = False

    def dismiss(self) -> None:
        """Do not ask again until refdiver is restarted."""
        with self._lock:
            self._dismissed = True

    def save(self, text: str) -> None:
        """Write the address to the config file and use it from now on.

        Raises ``ValueError`` for something that is not an address and
        ``watchcfg.WatchConfigError`` if the file cannot be edited.
        """
        from refdiver import watchcfg  # imported late: only needed here

        address = text.strip()
        if not valid_address(address):
            raise ValueError("That is not a valid email address.")
        if self._config_path is None:
            raise watchcfg.WatchConfigError("There is no config file to save the address in.")
        watchcfg.set_mailto(self._config_path, address)
        with self._lock:
            self._address = address
            self._refused = False


def as_contact(value: str | Contact, config_path: str | Path | None = None) -> Contact:
    """``value`` itself, or a new ``Contact`` for an address given as text."""
    return value if isinstance(value, Contact) else Contact(value, config_path)
