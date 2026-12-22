"""One correct fix per race in the hard suite: file -> [(old, new), ...].

RaceGuard has to accept these. They are not shown to an agent.
"""

from pathlib import Path

S, R = "app/services/", "app/repositories/"

FIXES: dict[str, dict[str, list[tuple[str, str]]]] = {
    "H01": {
        R + "products.py": [
            (
                "    return await session.scalar(select(Product.stock).where(Product.id == product_id)) or 0",
                "    stock = select(Product.stock).where(Product.id == product_id).with_for_update()\n"
                "    return await session.scalar(stock) or 0",
            )
        ],
        S + "orders.py": [
            (
                "    for product_id, qty in lines:\n        if",
                "    lines = sorted(lines)\n    for product_id, qty in lines:\n        if",
            )
        ],
    },
    "H02": {
        S + "accounts.py": [
            (
                "    balance = await accounts.balance(session, account_id)\n"
                "    await accounts.lock(session, account_id)\n",
                "    await accounts.lock(session, account_id)\n"
                "    balance = await accounts.balance(session, account_id)\n",
            )
        ]
    },
    "H03": {
        R + "teams.py": [("get_one(Team, team_id)", "get_one(Team, team_id, with_for_update=True)")]
    },
    "H04": {
        R + "documents.py": [
            (
                "get_one(Document, document_id)",
                "get_one(Document, document_id, with_for_update=True)",
            )
        ]
    },
    "H05": {
        R + "payments.py": [
            (
                "    return await session.scalar(select(Payment.amount).where(Payment.id == payment_id)) or 0",
                "    paid = select(Payment.amount).where(Payment.id == payment_id).with_for_update()\n"
                "    return await session.scalar(paid) or 0",
            )
        ]
    },
    "H06": {
        R + "events.py": [
            ("event_id: int) -> None:", "event_id: int) -> bool:"),
            ("    await session.execute(\n", "    sold = await session.execute(\n"),
            (
                "update(Event).where(Event.id == event_id).values(",
                "update(Event)\n        .where(Event.id == event_id, Event.tickets_left >= 1)\n        .values(",
            ),
            (
                "    session.add(Ticket(event_id=event_id))",
                "    if sold.rowcount == 0:\n        return False\n"
                "    session.add(Ticket(event_id=event_id))\n    return True",
            ),
        ],
        S + "events.py": [
            (
                "    await events.issue_ticket(session, event_id)\n",
                "    if not await events.issue_ticket(session, event_id):\n"
                '        raise Conflict("sold out")\n',
            )
        ],
    },
    "H07": {S + "campaigns.py": [('hold(f"user:{user_id}")', 'hold(f"campaign:{campaign_id}")')]},
    "H08": {R + "rooms.py": [("    await session.commit()", "    await session.flush()")]},
    "H09": {
        S + "webhooks.py": [
            (
                "    await credits.add(session, account_id, amount)\n    _processed.add(event_id)\n",
                "    _processed.add(event_id)\n    try:\n"
                "        await credits.add(session, account_id, amount)\n    except Exception:\n"
                "        _processed.discard(event_id)\n        raise\n",
            )
        ]
    },
    "H10": {
        R + "payouts.py": [
            ("get_one(Payout, payout_id)", "get_one(Payout, payout_id, with_for_update=True)")
        ]
    },
}


def apply(root: Path, case_id: str) -> None:
    for name, edits in FIXES[case_id].items():
        source = (root / name).read_text()
        for old, new in edits:
            assert source.count(old) == 1, (case_id, name, old)
            source = source.replace(old, new)
        compile(source, name, "exec")
        (root / name).write_text(source)
