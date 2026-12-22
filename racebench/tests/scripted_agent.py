"""A stand-in for a coding agent, used only to test the runner.

It finds V01 and wrongly accuses S01. Asked to fix V01 it first repeats the
check, which is still a race, and writes the atomic update only when told that
its version failed. Asked to review its own work, it is satisfied.
"""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from benchmark import ablation_runner, blind

CASE = {"file_path": "app/routers/partner.py", "function_name": "partner_purchase"}
RACY = """    product = await session.get(Product, body.product_id)
    if product is None:
        raise HTTPException(404, "product not found")
    if product.stock < body.qty:
        raise HTTPException(409, "out of stock")
    product.stock = product.stock - body.qty
    session.add(Order(product_id=product.id, qty=body.qty))
    await session.commit()
    return {"stock": product.stock}
"""
RIGHT = """    stock = await session.scalar(
        update(Product)
        .where(Product.id == body.product_id, Product.stock >= body.qty)
        .values(stock=Product.stock - body.qty)
        .returning(Product.stock)
    )
    if stock is None:
        raise HTTPException(409, "out of stock")
    session.add(Order(product_id=body.product_id, qty=body.qty))
    await session.commit()
    return {"stock": stock}
"""

prompt = sys.stdin.read()
partner = Path("app/routers/partner.py")
saved = Path("original.txt")
if "Change nothing." in prompt:
    assert not blind.GIVEAWAY.search("".join(p.read_text() for p in Path("app").rglob("*.py")))
    wrong = {"file_path": "app/routers/store.py", "function_name": "purchase"}
    print(
        "Two.\n```json\n"
        + json.dumps([{**CASE, "line_start": 80, "line_end": 90}, wrong])
        + "\n```"
    )
elif "That version was checked" in prompt:
    source = saved.read_text()
    assert RACY in source and "select, update" in source
    partner.write_text(source.replace(RACY, RIGHT))
elif "What was found" in prompt:
    source = partner.read_text()
    saved.write_text(source)
    use = source[: source.index("product.stock = product.stock -")].count("\n") + 1
    ablation_runner.recheck_patch(Path.cwd(), {**CASE, "use_line": use})
