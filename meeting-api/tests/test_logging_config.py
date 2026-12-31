"""db.log gets SQLAlchemy warnings and errors, not every statement."""
import logging
import os

import pytest

import app.main  # noqa: F401  (runs setup_logging)


def test_sql_statements_stay_out_of_db_log_by_default():
    if os.environ.get("LOG_DB_LEVEL"):
        pytest.skip("LOG_DB_LEVEL is set in this environment")
    engine_log = logging.getLogger("sqlalchemy.engine")
    assert engine_log.level == logging.WARNING
    assert not engine_log.isEnabledFor(logging.INFO)
    assert engine_log.isEnabledFor(logging.WARNING)
