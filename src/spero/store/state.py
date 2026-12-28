# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-12-28
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: Open the store that holds supervision state (requested stops, breaker), or do
#              without it when the default location cannot be written.

"""Open the store that holds supervision state, or do without it.

`spero serve` and `spero top` keep requested stops in the store even when they do
not persist events. Nobody asked them for a database, so a read-only working
directory must not stop them from supervising.
"""

from __future__ import annotations

import logging

from sqlalchemy import Engine
from sqlalchemy.exc import OperationalError

from spero.config import Settings, settings
from spero.store.db import init_db, make_engine

logger = logging.getLogger(__name__)


def open_state_store() -> Engine | None:
    """The configured store, or None if the default one cannot be opened.

    A location set on purpose that does not work is an error and raises: falling
    back would silently ignore the stops recorded there.
    """
    engine = make_engine(settings.database_url)
    try:
        init_db(engine)
    except OperationalError as exc:
        engine.dispose()
        if settings.database_url != Settings.model_fields["database_url"].default:
            raise
        logger.warning(
            "cannot open %s (%s): state such as requested stops is kept in memory and lost "
            "on exit, and other spero commands do not see it; set SPERO_DATABASE_URL to a "
            "writable location to keep it",
            settings.database_url,
            exc.orig,
        )
        return None
    return engine
