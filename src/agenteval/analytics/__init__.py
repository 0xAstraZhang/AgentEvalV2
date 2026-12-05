"""Progressive, offline analysis of AgentEval ledgers."""

from functools import wraps


def read_snapshot(fn):
    """Keep all component queries on one committed WAL snapshot."""

    @wraps(fn)
    def read(store, *args, **kwargs):
        if store.db.in_transaction:
            return fn(store, *args, **kwargs)
        with store.db:
            store.db.execute("BEGIN")
            return fn(store, *args, **kwargs)

    return read
