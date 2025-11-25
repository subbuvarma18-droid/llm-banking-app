import os
import sqlite3
from datetime import datetime

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field
from dotenv import load_dotenv
import requests


# -----------------------
# Load environment
# -----------------------

load_dotenv()

LLM_API_KEY = os.getenv("LLM_API_KEY")
LLM_API_URL = os.getenv("LLM_API_URL", "https://api.openai.com/v1/chat/completions")
LLM_MODEL = os.getenv("LLM_MODEL", "gpt-4.1-mini")

if not LLM_API_KEY:
    raise RuntimeError("LLM_API_KEY is not set in .env")


# -----------------------
# FastAPI app setup
# -----------------------

app = FastAPI(title="LLM Banking App (Demo)")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],  # allow React on localhost:3000
    allow_methods=["*"],
    allow_headers=["*"],
)

# -----------------------
# Database (SQLite)
# -----------------------

DB_PATH = "bank.db"

conn = sqlite3.connect(DB_PATH, check_same_thread=False)
conn.row_factory = sqlite3.Row


def init_db():
    with conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT UNIQUE NOT NULL,
                password TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS accounts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                name TEXT NOT NULL,
                balance REAL NOT NULL DEFAULT 0,
                FOREIGN KEY (user_id) REFERENCES users(id)
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS transactions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                from_account_id INTEGER,
                to_account_id INTEGER,
                amount REAL NOT NULL,
                created_at TEXT NOT NULL,
                description TEXT,
                FOREIGN KEY (from_account_id) REFERENCES accounts(id),
                FOREIGN KEY (to_account_id) REFERENCES accounts(id)
            )
            """
        )


@app.on_event("startup")
def on_startup():
    init_db()


# -----------------------
# Pydantic models
# -----------------------

class RegisterUserRequest(BaseModel):
    username: str = Field(..., min_length=3, max_length=50)
    password: str = Field(..., min_length=4, max_length=100)


class RegisterUserResponse(BaseModel):
    id: int
    username: str


class LoginRequest(BaseModel):
    username: str
    password: str


class LoginResponse(BaseModel):
    id: int
    username: str


class CreateAccountRequest(BaseModel):
    user_id: int
    name: str = Field(..., min_length=1, max_length=100)
    initial_balance: float = 0.0


class AccountResponse(BaseModel):
    id: int
    user_id: int
    name: str
    balance: float


class TransferRequest(BaseModel):
    from_account_id: int
    to_account_id: int
    amount: float = Field(..., gt=0)
    description: str | None = None


class TransactionResponse(BaseModel):
    id: int
    from_account_id: int | None
    to_account_id: int | None
    amount: float
    created_at: str
    description: str | None


class ChatRequest(BaseModel):
    account_id: int
    question: str = Field(..., min_length=3)


class ChatResponse(BaseModel):
    answer: str


# -----------------------
# Helper functions
# -----------------------

def get_account(account_id: int):
    cur = conn.execute("SELECT * FROM accounts WHERE id = ?", (account_id,))
    return cur.fetchone()


def get_transactions_for_account(account_id: int, limit: int = 20):
    cur = conn.execute(
        """
        SELECT * FROM transactions
        WHERE from_account_id = ? OR to_account_id = ?
        ORDER BY id DESC
        LIMIT ?
        """,
        (account_id, account_id, limit),
    )
    return cur.fetchall()


# -----------------------
# User routes (register + login + list accounts)
# -----------------------

@app.post("/users/register", response_model=RegisterUserResponse)
def register_user(body: RegisterUserRequest):
    try:
        with conn:
            cur = conn.execute(
                "INSERT INTO users (username, password) VALUES (?, ?)",
                (body.username, body.password),   # store plain password for now
            )
            user_id = cur.lastrowid
    except sqlite3.IntegrityError:
        raise HTTPException(status_code=400, detail="Username already exists")

    return RegisterUserResponse(id=user_id, username=body.username)



@app.post("/users/login", response_model=LoginResponse)
def login_user(body: LoginRequest):
    cur = conn.execute(
        "SELECT * FROM users WHERE username = ? AND password = ?",
        (body.username, body.password),
    )
    row = cur.fetchone()
    if not row:
        raise HTTPException(status_code=401, detail="Invalid username or password")

    return LoginResponse(id=row["id"], username=row["username"])


@app.get("/users/{user_id}/accounts", response_model=list[AccountResponse])
def list_accounts_for_user(user_id: int):
    cur = conn.execute(
        "SELECT * FROM accounts WHERE user_id = ? ORDER BY id ASC", (user_id,)
    )
    rows = cur.fetchall()
    return [
        AccountResponse(
            id=r["id"], user_id=r["user_id"], name=r["name"], balance=r["balance"]
        )
        for r in rows
    ]


# -----------------------
# Account + transaction routes
# -----------------------

@app.post("/accounts", response_model=AccountResponse)
def create_account(body: CreateAccountRequest):
    cur = conn.execute("SELECT id FROM users WHERE id = ?", (body.user_id,))
    user = cur.fetchone()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    with conn:
        cur = conn.execute(
            "INSERT INTO accounts (user_id, name, balance) VALUES (?, ?, ?)",
            (body.user_id, body.name, body.initial_balance),
        )
        acc_id = cur.lastrowid

        acc_row = conn.execute(
            "SELECT * FROM accounts WHERE id = ?", (acc_id,)
        ).fetchone()

    return AccountResponse(
        id=acc_row["id"],
        user_id=acc_row["user_id"],
        name=acc_row["name"],
        balance=acc_row["balance"],
    )


@app.get("/accounts/{account_id}", response_model=AccountResponse)
def get_account_details(account_id: int):
    row = get_account(account_id)
    if not row:
        raise HTTPException(status_code=404, detail="Account not found")

    return AccountResponse(
        id=row["id"],
        user_id=row["user_id"],
        name=row["name"],
        balance=row["balance"],
    )


@app.post("/transfer", response_model=list[TransactionResponse])
def transfer(body: TransferRequest):
    if body.from_account_id == body.to_account_id:
        raise HTTPException(status_code=400, detail="Cannot transfer to same account")

    from_acc = get_account(body.from_account_id)
    to_acc = get_account(body.to_account_id)

    if not from_acc or not to_acc:
        raise HTTPException(status_code=404, detail="One or both accounts not found")

    if from_acc["balance"] < body.amount:
        raise HTTPException(status_code=400, detail="Insufficient balance")

    now = datetime.utcnow().isoformat()

    with conn:
        conn.execute(
            "UPDATE accounts SET balance = balance - ? WHERE id = ?",
            (body.amount, body.from_account_id),
        )
        conn.execute(
            "UPDATE accounts SET balance = balance + ? WHERE id = ?",
            (body.amount, body.to_account_id),
        )

        cur = conn.execute(
            """
            INSERT INTO transactions
                (from_account_id, to_account_id, amount, created_at, description)
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                body.from_account_id,
                body.to_account_id,
                body.amount,
                now,
                body.description,
            ),
        )
        tx_id = cur.lastrowid

        tx_row = conn.execute(
            "SELECT * FROM transactions WHERE id = ?", (tx_id,)
        ).fetchone()

    resp = TransactionResponse(
        id=tx_row["id"],
        from_account_id=tx_row["from_account_id"],
        to_account_id=tx_row["to_account_id"],
        amount=tx_row["amount"],
        created_at=tx_row["created_at"],
        description=tx_row["description"],
    )

    return [resp]


@app.get("/transactions", response_model=list[TransactionResponse])
def list_transactions(account_id: int, limit: int = 20):
    rows = get_transactions_for_account(account_id, limit)
    return [
        TransactionResponse(
            id=r["id"],
            from_account_id=r["from_account_id"],
            to_account_id=r["to_account_id"],
            amount=r["amount"],
            created_at=r["created_at"],
            description=r["description"],
        )
        for r in rows
    ]


# -----------------------
# LLM Chat endpoint
# -----------------------

@app.post("/chat", response_model=ChatResponse)
def chat_with_llm(body: ChatRequest):
    txs = get_transactions_for_account(body.account_id, limit=10)
    if not txs:
        tx_text = "No transactions found."
    else:
        lines = []
        for tx in txs:
            lines.append(
                f"{tx['created_at']}: "
                f"from={tx['from_account_id']} "
                f"to={tx['to_account_id']} "
                f"amount={tx['amount']} "
                f"desc={tx['description'] or ''}"
            )
        tx_text = "\n".join(lines)

    system_prompt = (
        "You are a helpful banking assistant. "
        "You can only answer based on the user's question and the given transaction data. "
        "Do NOT claim to see real bank systems. Clearly say this is a demo."
    )

    user_prompt = (
        f"User question: {body.question}\n\n"
        f"Recent transactions for account {body.account_id}:\n{tx_text}"
    )

    headers = {
        "Authorization": f"Bearer {LLM_API_KEY}",
        "Content-Type": "application/json",
    }

    payload = {
        "model": LLM_MODEL,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
    }

    try:
        resp = requests.post(LLM_API_URL, headers=headers, json=payload, timeout=30)
        resp.raise_for_status()
    except requests.RequestException as e:
        raise HTTPException(status_code=500, detail=f"LLM request failed: {e}")

    data = resp.json()

    try:
        answer = data["choices"][0]["message"]["content"]
    except (KeyError, IndexError):
        raise HTTPException(status_code=500, detail="Unexpected LLM response format")

    return ChatResponse(answer=answer)


@app.get("/")
def read_root():
    return {"status": "ok", "message": "LLM Banking App demo is running"}
