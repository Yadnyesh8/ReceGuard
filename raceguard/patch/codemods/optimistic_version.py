"""optimistic_version: make the write conditional on the row not having moved.

rowcount 0 means somebody else won; the caller retries or reports a conflict.
This is the same mechanism the web exposes as ETag plus If-Match, where a stale
validator yields 412 Precondition Failed and the client must re-fetch before
retrying. Ships with a version column migration.
"""

from __future__ import annotations

from .base import Bail, StrategyCommand

DESCRIPTION = "Make the write conditional on the version that was read."


class OptimisticVersionCommand(StrategyCommand):
    DESCRIPTION = DESCRIPTION

    def rewrite(self):
        rows = {name for _, name in self.loaded_names()}
        write = next((w for w in self.row_writes() if w.index == self.write), None)
        if write is None or write.row not in rows:
            raise Bail("the new value is not assigned to the loaded row in this block")
        model, version, pk = self.target.model, self.target.version_column, self.primary_key()
        row, column, value = write.row, write.column, self.code(write.value)
        if write.op:
            value = f"{row}.{column} {write.op} ({value})"

        self.add_import("sqlalchemy", "update")
        if "HTTPException" not in self._module.code:
            # FastAPI's HTTPException subclasses this one and is handled the same.
            self.add_import("starlette.exceptions", "HTTPException")
        self.notes.append(
            f"{model} needs a mapped `{version}` column before this runs, for example "
            f"`{version}: Mapped[int] = mapped_column(default=1)`, plus the migration. "
            f"Every other writer of the row must increase it too"
        )
        self.notes.append(
            f"this covers the gap inside the handler. To also reject a client that "
            f"edited an old copy, have it send the {version} it was shown and compare that"
        )
        name = self.result_name(self.write)
        return self.swap(
            self.write,
            {self.write},
            f"{name} = {self.await_kw}{self.session}.execute(\n"
            f"    update({model})\n"
            f"    .where(\n"
            f"        {model}.{pk} == {row}.{pk},\n"
            f"        {model}.{version} == {row}.{version},\n"
            f"    )\n"
            f"    .values({column}={value}, {version}={model}.{version} + 1)\n"
            f")\n"
            f"if {name}.rowcount == 0:\n"
            f"    # Somebody else changed this row after it was read.\n"
            f'    raise HTTPException(status_code=409, detail="stale version")\n'
            f"{self.refresh(row, column, self.write, {self.write})}",
        )
