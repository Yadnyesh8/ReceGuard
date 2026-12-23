"""advisory_lock: serialise a critical section keyed by the group.

For rules that span rows or tables, where no single row can carry the lock:
"at most five members per team", "at most three active sessions".

The _xact_ variant is deliberate. A transaction scoped lock releases on COMMIT,
which is what you want behind a connection pool; a session scoped one leaks
when the connection is returned still holding it, and the leak only shows up
under load.
"""

from __future__ import annotations

import libcst as cst

from .base import Bail, StrategyCommand, _bound_names, _referenced_names

DESCRIPTION = "Serialise a multi-row critical section with a transaction advisory lock."


class AdvisoryLockCommand(StrategyCommand):
    DESCRIPTION = DESCRIPTION

    def rewrite(self):
        key = self.target.lock_key
        if not self.target.resolved_key:
            raise Bail(
                "the value to key the lock on could not be recovered from the "
                "handler, and a lock keyed on an invented name is not a lock"
            )
        if _referenced_names([cst.parse_expression(key)]) & _bound_names(self.body[self.read :]):
            raise Bail("the value to key the lock on is not known before the read")
        self.add_import("sqlalchemy", "func")
        self.add_import("sqlalchemy", "select")
        self.notes.append(
            f"the lock key is {key}; any other handler enforcing this "
            f"same limit must use an identical key or the lock serialises nothing"
        )
        return self.swap(
            self.read,
            (),
            f"# Transaction scoped advisory lock: released on COMMIT, so it cannot\n"
            f"# leak back into the pool the way a session scoped lock does. Every\n"
            f"# handler touching this invariant must take the SAME key.\n"
            f"{self.await_kw}{self.session}.execute(\n"
            f"    select(func.pg_advisory_xact_lock(func.hashtext({key})))\n"
            f")\n",
        )
