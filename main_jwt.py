import os
import sqlite3
from datetime import datetime, timedelta

from fastapi import FastAPI, HTTPException, Depends, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.security import OAuth2PasswordBearer, OAuth2PasswordRequestForm
from pydantic import BaseModel, Field
from dotenv import load_dotenv
import requests

from passlib.context import CryptContext
from jose import JWTError, jwt

# ---------- ENV ----------

load_dotenv()

LLM_API_KEY = os.getenv("LLM_API_KEY")
LLM_API_URL = os.getenv("LLM_API_URL", "https://api.openai.com/v1/chat/completions")
LLM_MODEL = os.getenv("LLM_MODEL", "gpt-4.1-mini")

if not LLM_API_KEY:
  raise RuntimeError("LLM_API_KEY not set in .env")

SECRET_KEY = os.getenv("JWT_SECRET_KEY", "change_me_very_secret")
ALGORITHM = "HS256"
ACCESS_TOKEN_EXPIRE_MINUTES = 60

# ---------- SECURITY ----------

pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")
oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/auth/login")


def hash_password(password: str) -> str:
  return pwd_context.hash(password)


def verify_password(plain: str, hashed: str) -> bool:
  return pwd_context.verify(plain, hashed)


def create_access_token(data: dict, expires_delta: timedelta | None = None):
  to_encode = data.copy()
  expire = datetime.utcnow() + (expires_delta or timedelta(minutes=15))
  to_encode.update({"exp": expire})
  return jwt.encode(to_encode, SECRET_KEY, algorithm=ALGORITHM)


# ---------- FASTAPI APP ----------

app = FastAPI(title="LLM Banking App (JWT Secure Demo)")

app.add_middleware(
  CORSMiddleware,
  allow_origins=["*"],
  allow_methods=["*"],
  allow_headers=["*"],
)

# ---------- DB ----------

DB_PATH = "bank_jwt.db"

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


# ---------- SCHEMAS ----------

class RegisterUserRequest(BaseModel):
  username: str = Field(..., min_length=3, max_length=50)
  password: str = Field(..., min_length=4, max_length=100)


class UserInfo(BaseModel):
  id: int
  username: str


class Token(BaseModel):
  access_token: str
  token_type: str = "bearer"


class CreateAccountRequest(BaseModel):
  name: str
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
  question: str


class ChatResponse(BaseModel):
  answer: str


# ---------- HELPERS ----------

def get_user_by_username(username: str):
  cur = conn.execute("SELECT * FROM users WHERE username = ?", (username,))
  return cur.fetchone()


def get_user(user_id: int):
  cur = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,))
  return cur.fetchone()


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


async def get_current_user(token: str = Depends(oauth2_scheme)):
  cred_exc = HTTPException(
    status_code=status.HTTP_401_UNAUTHORIZED,
    detail="Could not validate credentials",
    headers={"WWW-Authenticate": "Bearer"},
  )
  try:
    payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
    user_id = payload.get("sub")
    if user_id is None:
      raise cred_exc
  except JWTError:
    raise cred_exc

  row = get_user(int(user_id))
  if not row:
    raise cred_exc
  return row


# ---------- AUTH ROUTES ----------

@app.post("/auth/register", response_model=UserInfo)
def auth_register(body: RegisterUserRequest):
  hashed = hash_password(body.password)
  try:
    with conn:
      cur = conn.execute(
        "INSERT INTO users (username, password) VALUES (?, ?)",
        (body.username, hashed),
      )
      user_id = cur.lastrowid
  except sqlite3.IntegrityError:
    raise HTTPException(status_code=400, detail="Username already exists")

  return UserInfo(id=user_id, username=body.username)


@app.post("/auth/login", response_model=Token)
def auth_login(form: OAuth2PasswordRequestForm = Depends()):
  row = get_user_by_username(form.username)
  if not row or not verify_password(form.password, row["password"]):
    raise HTTPException(status_code=401, detail="Invalid username or password")

  token = create_access_token(
    {"sub": row["id"]}, timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES)
  )
  return Token(access_token=token)


@app.get("/auth/me", response_model=UserInfo)
def auth_me(current_user=Depends(get_current_user)):
  return UserInfo(id=current_user["id"], username=current_user["username"])


# ---------- ACCOUNT / TX ROUTES (SECURED) ----------

@app.post("/accounts", response_model=AccountResponse)
def create_account(body: CreateAccountRequest, current_user=Depends(get_current_user)):
  with conn:
    cur = conn.execute(
      "INSERT INTO accounts (user_id, name, balance) VALUES (?, ?, ?)",
      (current_user["id"], body.name, body.initial_balance),
    )
    acc_id = cur.lastrowid
    row = conn.execute("SELECT * FROM accounts WHERE id = ?", (acc_id,)).fetchone()

  return AccountResponse(
    id=row["id"], user_id=row["user_id"], name=row["name"], balance=row["balance"]
  )


@app.get("/users/me/accounts", response_model=list[AccountResponse])
def list_my_accounts(current_user=Depends(get_current_user)):
  cur = conn.execute(
    "SELECT * FROM accounts WHERE user_id = ? ORDER BY id ASC",
    (current_user["id"],),
  )
  rows = cur.fetchall()
  return [
    AccountResponse(
      id=r["id"], user_id=r["user_id"], name=r["name"], balance=r["balance"]
    )
    for r in rows
  ]


@app.get("/accounts/{account_id}", response_model=AccountResponse)
def get_account_details(account_id: int, current_user=Depends(get_current_user)):
  row = get_account(account_id)
  if not row or row["user_id"] != current_user["id"]:
    raise HTTPException(status_code=404, detail="Account not found")
  return AccountResponse(
    id=row["id"], user_id=row["user_id"], name=row["name"], balance=row["balance"]
  )


@app.post("/transfer", response_model=list[TransactionResponse])
def transfer(body: TransferRequest, current_user=Depends(get_current_user)):
  from_acc = get_account(body.from_account_id)
  to_acc = get_account(body.to_account_id)

  if not from_acc or not to_acc:
    raise HTTPException(status_code=404, detail="One or both accounts not found")
  if from_acc["user_id"] != current_user["id"] or to_acc["user_id"] != current_user["id"]:
    raise HTTPException(status_code=403, detail="Not your account")
  if from_acc["id"] == to_acc["id"]:
    raise HTTPException(status_code=400, detail="Cannot transfer to same account")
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
      INSERT INTO transactions (from_account_id, to_account_id, amount, created_at, description)
      VALUES (?, ?, ?, ?, ?)
      """,
      (body.from_account_id, body.to_account_id, body.amount, now, body.description),
    )
    tx_id = cur.lastrowid
    tx = conn.execute("SELECT * FROM transactions WHERE id = ?", (tx_id,)).fetchone()

  return [
    TransactionResponse(
      id=tx["id"],
      from_account_id=tx["from_account_id"],
      to_account_id=tx["to_account_id"],
      amount=tx["amount"],
      created_at=tx["created_at"],
      description=tx["description"],
    )
  ]


@app.get("/transactions", response_model=list[TransactionResponse])
def list_transactions(account_id: int, limit: int = 20, current_user=Depends(get_current_user)):
  row = get_account(account_id)
  if not row or row["user_id"] != current_user["id"]:
    raise HTTPException(status_code=404, detail="Account not found")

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


# ---------- LLM CHAT (SECURED) ----------

@app.post("/chat", response_model=ChatResponse)
def chat_with_llm(body: ChatRequest, current_user=Depends(get_current_user)):
  row = get_account(body.account_id)
  if not row or row["user_id"] != current_user["id"]:
    raise HTTPException(status_code=404, detail="Account not found")

  txs = get_transactions_for_account(body.account_id, limit=10)
  if not txs:
    tx_text = "No transactions found."
  else:
    lines = []
    for tx in txs:
      lines.append(
        f"{tx['created_at']}: from={tx['from_account_id']} to={tx['to_account_id']} "
        f"amount={tx['amount']} desc={tx['description'] or ''}"
      )
    tx_text = "\n".join(lines)

  system_prompt = (
    "You are an assistant for a DEMO banking app. "
    "Only use the provided transaction data. Mention that this is a demo."
  )
  user_prompt = f"User question: {body.question}\n\nTransactions:\n{tx_text}"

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
    raise HTTPException(status_code=500, detail="Unexpected LLM response")

  return ChatResponse(answer=answer)


@app.get("/")
def root():
  return {"status": "ok", "message": "JWT-secure LLM Banking App running"}
