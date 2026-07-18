import secrets
import string
from datetime import datetime, timezone
from pathlib import Path

import aiosqlite
from fastapi import FastAPI, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from jinja2 import Environment, FileSystemLoader, select_autoescape

BASE_DIR = Path(__file__).resolve().parent
TEMPLATES_DIR = BASE_DIR / "templates"

env = Environment(loader=FileSystemLoader(str(TEMPLATES_DIR)), autoescape=select_autoescape(["html"]))

app = FastAPI(title="splitkit")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _gen_id(length: int = 8) -> str:
    chars = string.ascii_lowercase + string.digits
    return "".join(secrets.choice(chars) for _ in range(length))


async def get_db():
    db = await aiosqlite.connect(str(BASE_DIR / "splitkit.db"))
    db.row_factory = aiosqlite.Row
    return db


async def init_db():
    db = await get_db()
    await db.execute("""
        CREATE TABLE IF NOT EXISTS splits (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            created_at TEXT NOT NULL
        )
    """)
    await db.execute("""
        CREATE TABLE IF NOT EXISTS members (
            split_id TEXT NOT NULL,
            name TEXT NOT NULL,
            PRIMARY KEY (split_id, name),
            FOREIGN KEY (split_id) REFERENCES splits(id) ON DELETE CASCADE
        )
    """)
    await db.execute("""
        CREATE TABLE IF NOT EXISTS expenses (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            split_id TEXT NOT NULL,
            description TEXT NOT NULL,
            amount REAL NOT NULL,
            paid_by TEXT NOT NULL,
            created_at TEXT NOT NULL,
            FOREIGN KEY (split_id) REFERENCES splits(id) ON DELETE CASCADE
        )
    """)
    await db.execute("PRAGMA foreign_keys = ON")
    await db.commit()
    await db.close()


def render(template_name: str, **context) -> str:
    template = env.get_template(template_name)
    return template.render(**context)


# --- Routes ---

@app.on_event("startup")
async def startup():
    await init_db()


@app.get("/", response_class=HTMLResponse)
async def landing():
    return render("index.html", split=None)


@app.post("/create")
async def create_split(name: str = Form(...)):
    split_id = _gen_id()
    db = await get_db()
    try:
        await db.execute(
            "INSERT INTO splits (id, name, created_at) VALUES (?, ?, ?)",
            (split_id, name, _now()),
        )
        await db.commit()
    finally:
        await db.close()
    return RedirectResponse(f"/{split_id}", status_code=303)


@app.get("/{split_id}", response_class=HTMLResponse)
async def view_split(split_id: str):
    db = await get_db()
    try:
        split = await db.execute_fetchall("SELECT * FROM splits WHERE id = ?", (split_id,))
        if not split:
            return HTMLResponse(render("index.html", split=None, error="Split not found"), status_code=404)
        split = split[0]
        members = await db.execute_fetchall(
            "SELECT name FROM members WHERE split_id = ? ORDER BY name", (split_id,)
        )
        expenses = await db.execute_fetchall(
            "SELECT id, split_id, description, amount, paid_by, created_at FROM expenses WHERE split_id = ? ORDER BY created_at DESC",
            (split_id,),
        )
        balances = _compute_balances(members, expenses)
        simplified = _simplify_debts(balances)
    finally:
        await db.close()

    return render(
        "index.html",
        split=split,
        members=[m["name"] for m in members],
        expenses=expenses,
        balances=balances,
        simplified=simplified,
    )


@app.post("/{split_id}/members", response_class=HTMLResponse)
async def add_member(split_id: str, name: str = Form(...)):
    name = name.strip()
    if not name:
        return HTMLResponse("", status_code=400)
    db = await get_db()
    try:
        await db.execute(
            "INSERT OR IGNORE INTO members (split_id, name) VALUES (?, ?)",
            (split_id, name),
        )
        await db.commit()
        members = await db.execute_fetchall(
            "SELECT name FROM members WHERE split_id = ? ORDER BY name", (split_id,)
        )
    finally:
        await db.close()
    return HTMLResponse(_render_members(split_id, [m["name"] for m in members]))


@app.delete("/{split_id}/members/{name}", response_class=HTMLResponse)
async def remove_member(split_id: str, name: str):
    db = await get_db()
    try:
        await db.execute(
            "DELETE FROM members WHERE split_id = ? AND name = ?", (split_id, name)
        )
        await db.execute(
            "DELETE FROM expenses WHERE split_id = ? AND paid_by = ?", (split_id, name)
        )
        await db.commit()
        members = await db.execute_fetchall(
            "SELECT name FROM members WHERE split_id = ? ORDER BY name", (split_id,)
        )
        expenses = await db.execute_fetchall(
            "SELECT id, split_id, description, amount, paid_by, created_at FROM expenses WHERE split_id = ? ORDER BY created_at DESC",
            (split_id,),
        )
        balances = _compute_balances(members, expenses)
        simplified = _simplify_debts(balances)
    finally:
        await db.close()

    resp = HTMLResponse(
        _render_members(split_id, [m["name"] for m in members])
        + _render_expenses(expenses)
        + _render_balances(balances, simplified)
    )
    resp.headers["HX-Trigger"] = "refreshBalances"
    return resp


@app.post("/{split_id}/expenses", response_class=HTMLResponse)
async def add_expense(
    split_id: str,
    description: str = Form(...),
    amount: float = Form(...),
    paid_by: str = Form(...),
):
    if amount <= 0:
        return HTMLResponse('<div class="text-red-400 text-sm mt-1">Amount must be positive</div>', status_code=400)

    db = await get_db()
    try:
        await db.execute(
            "INSERT INTO expenses (split_id, description, amount, paid_by, created_at) VALUES (?, ?, ?, ?, ?)",
            (split_id, description.strip(), amount, paid_by, _now()),
        )
        await db.commit()
        expenses = await db.execute_fetchall(
            "SELECT id, split_id, description, amount, paid_by, created_at FROM expenses WHERE split_id = ? ORDER BY created_at DESC",
            (split_id,),
        )
        members = await db.execute_fetchall(
            "SELECT name FROM members WHERE split_id = ? ORDER BY name", (split_id,)
        )
        balances = _compute_balances(members, expenses)
        simplified = _simplify_debts(balances)
    finally:
        await db.close()

    resp = HTMLResponse(
        _render_expenses(expenses) + _render_balances(balances, simplified)
    )
    resp.headers["HX-Trigger"] = "refreshBalances"
    return resp


@app.delete("/{split_id}/expenses/{expense_id}", response_class=HTMLResponse)
async def remove_expense(split_id: str, expense_id: int):
    db = await get_db()
    try:
        await db.execute(
            "DELETE FROM expenses WHERE id = ? AND split_id = ?",
            (expense_id, split_id),
        )
        await db.commit()
        expenses = await db.execute_fetchall(
            "SELECT id, split_id, description, amount, paid_by, created_at FROM expenses WHERE split_id = ? ORDER BY created_at DESC",
            (split_id,),
        )
        members = await db.execute_fetchall(
            "SELECT name FROM members WHERE split_id = ? ORDER BY name", (split_id,)
        )
        balances = _compute_balances(members, expenses)
        simplified = _simplify_debts(balances)
    finally:
        await db.close()

    resp = HTMLResponse(
        _render_expenses(expenses) + _render_balances(balances, simplified)
    )
    resp.headers["HX-Trigger"] = "refreshBalances"
    return resp


# --- Computation helpers ---

def _compute_balances(members: list, expenses: list) -> dict:
    balances = {m["name"]: 0.0 for m in members}
    n = len(members)
    if n == 0:
        return balances

    for exp in expenses:
        payer = exp["paid_by"]
        amt = exp["amount"]
        share = amt / n
        for m in members:
            name = m["name"]
            if name == payer:
                balances[name] += amt - share
            else:
                balances[name] -= share

    # Round to cents
    return {k: round(v, 2) for k, v in balances.items()}


def _simplify_debts(balances: dict) -> list:
    """Minimize transactions: who owes whom how much."""
    creditors = [(name, amt) for name, amt in balances.items() if amt > 0.01]
    debtors = [(name, -amt) for name, amt in balances.items() if amt < -0.01]
    creditors.sort(key=lambda x: -x[1])
    debtors.sort(key=lambda x: -x[1])

    transactions = []
    i = j = 0
    while i < len(creditors) and j < len(debtors):
        creditor, credit = creditors[i]
        debtor, debt = debtors[j]
        amount = round(min(credit, debt), 2)
        if amount > 0:
            transactions.append((debtor, creditor, amount))
        creditors[i] = (creditor, credit - amount)
        debtors[j] = (debtor, debt - amount)
        if creditors[i][1] < 0.01:
            i += 1
        if debtors[j][1] < 0.01:
            j += 1

    return transactions


# --- HTML partial renderers ---

def _render_members(split_id: str, members: list[str]) -> str:
    chips = "".join(
        f'<span class="inline-flex items-center gap-1 bg-slate-700 text-slate-200 px-3 py-1.5 rounded-full text-sm">'
        f'{m}'
        f'<button hx-delete="/{split_id}/members/{m}" hx-target="#members-expenses" hx-swap="outerHTML" '
        f'class="text-slate-400 hover:text-red-400 ml-1">&times;</button>'
        f'</span>'
        for m in members
    )
    if not chips:
        chips = '<span class="text-slate-500 text-sm">No members yet. Add people to split with.</span>'
    return f'<div id="member-chips" class="flex flex-wrap gap-2 mb-4">{chips}</div>'


def _render_expenses(expenses: list) -> str:
    if not expenses:
        return '<div id="expense-list" class="text-slate-500 text-sm text-center py-6">No expenses yet.</div>'

    rows = ""
    for exp in expenses:
        rows += f"""
        <div class="flex items-center justify-between py-2.5 border-b border-slate-700/50 last:border-0 group">
            <div class="min-w-0 flex-1">
                <div class="text-slate-200 text-sm truncate">{exp['description']}</div>
                <div class="text-slate-500 text-xs">paid by {exp['paid_by']}</div>
            </div>
            <div class="flex items-center gap-3 shrink-0">
                <span class="text-slate-200 font-mono text-sm">${exp['amount']:,.2f}</span>
                <button hx-delete="/{exp['split_id']}/expenses/{exp['id']}"
                        hx-target="#members-expenses" hx-swap="outerHTML"
                        class="text-slate-600 hover:text-red-400 opacity-0 group-hover:opacity-100 transition-opacity text-lg leading-none">&times;</button>
            </div>
        </div>"""

    return f'<div id="expense-list" class="divide-y divide-slate-700/50">{rows}</div>'


def _render_balances(balances: dict, simplified: list) -> str:
    if not balances:
        return ""

    settled = all(abs(v) < 0.01 for v in balances.values())

    if settled:
        summary = '<div class="text-emerald-400 text-sm font-medium">🎉 All settled up!</div>'
    else:
        lines = ""
        for debtor, creditor, amount in simplified:
            lines += f'<div class="text-slate-300 text-sm py-1"><span class="text-slate-200 font-medium">{debtor}</span> pays <span class="text-slate-200 font-medium">{creditor}</span> <span class="text-emerald-400 font-mono">${amount:,.2f}</span></div>'
        summary = f'<div class="space-y-0.5">{lines}</div>'

    return f"""
    <div id="balances-card" class="bg-slate-800/50 border border-slate-700 rounded-xl p-4 mt-4">
        <h3 class="text-sm font-semibold text-slate-400 uppercase tracking-wide mb-3">Settlement</h3>
        {summary}
    </div>
    """
