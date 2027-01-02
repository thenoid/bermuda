"""
Home Assistant backup platform for Bermuda.

The SQLite position history (``<config>/bermuda/position_history.sqlite``,
in WAL mode) sits in the config folder, so every Home Assistant backup copies
it. Copying a file that is being written can give a backup whose main file
and WAL do not match. Before a backup the recorder writes what it has
buffered, then the backend stops writing and checkpoints the WAL into the
main file; after the backup it writes again (see history.py, "Backups and
removal"). The pause is also recorded for the whole hass
(``history.begin_backup``), so a SQLite history started during the backup (an
options reload, say) does not touch its file either, and a history file that
is being opened when the backup starts is waited for (``history.BACKUP_OPEN_WAIT``
at most) before the copy.

Neither hook ever raises: a problem with the history must never stop a
backup. Only a running SQLite history is touched; InfluxDB and Off do nothing.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from .const import _LOGGER, DOMAIN
from .history import async_wait_for_opens, begin_backup, end_backup

if TYPE_CHECKING:
    from collections.abc import Iterator

    from homeassistant.core import HomeAssistant


def _recorders(hass: HomeAssistant) -> Iterator[Any]:
    """The position-history recorders of Bermuda's loaded config entries."""
    for entry in hass.config_entries.async_entries(DOMAIN):
        coordinator = getattr(getattr(entry, "runtime_data", None), "coordinator", None)
        recorder = getattr(coordinator, "history_recorder", None)
        if recorder is not None:
            yield recorder


async def async_pre_backup(hass: HomeAssistant) -> None:
    """A backup is starting: flush the position history, checkpoint its file and pause its writes."""
    sqlite = False
    for recorder in list(_recorders(hass)):
        sqlite = sqlite or bool(getattr(getattr(recorder, "backend", None), "local_file", False))
        try:
            await recorder.async_pre_backup()
        except Exception:  # noqa: BLE001 - the backup must go ahead whatever the history does
            _LOGGER.exception("Position history: could not prepare the history file for the backup")
    # Only now: the recorders above still had to flush. From here until the backup ends no SQLite
    # history writes, including one started in the meantime.
    begin_backup(hass, sqlite=sqlite)
    try:
        # A history file already being opened (a history starting right now) is not interrupted:
        # wait for it, so the backup does not copy it while it is created or migrated.
        await async_wait_for_opens(hass)
    except Exception:  # noqa: BLE001 - the backup must go ahead whatever the history does
        _LOGGER.exception("Position history: could not wait for the history file to open before the backup")


async def async_post_backup(hass: HomeAssistant) -> None:
    """The backup is over (or failed): the position history writes again."""
    end_backup(hass)
    for recorder in list(_recorders(hass)):
        try:
            recorder.post_backup()
        except Exception:  # noqa: BLE001 - never fail the backup's clean-up
            _LOGGER.exception("Position history: could not resume writing after the backup")
