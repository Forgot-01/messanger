"""Подготовка данных для нагрузочного теста.

Создаёт N пользователей через публичный API, логинит их, создаёт direct-чаты
парами (0-1, 2-3, ...) и заполняет каждый чат сообщениями, чтобы GET-ручки
работали на «живых» данных, а не на пустых таблицах.

Результат: loadtests/data/users.json — читается k6-сценарием.

ВАЖНО: на стенде должны быть выставлены
    RATE_LIMITER_ENABLED=False          (иначе login/create_chat упрутся в 4 req / 5 мин)
    ACCESS_TOKEN_EXPIRE_MINUTES=240     (иначе токены протухнут через 5 минут теста)

Запуск (из корня проекта, venv приложения — httpx уже в зависимостях):
    python loadtests/seed.py --base-url http://localhost:8000 --users 200 --messages 50
"""

import argparse
import asyncio
import json
import random
import string
import sys
from pathlib import Path

import httpx

API = "/api/v1"
PASSWORD = "LoadTest_Passw0rd!"
OUT = Path(__file__).parent / "data" / "users.json"


def rnd_text(n: int = 40) -> str:
    return "".join(random.choices(string.ascii_letters + "     ", k=n)).strip() or "hello"


async def ensure_user(client: httpx.AsyncClient, idx: int, prefix: str) -> dict:
    username = f"{prefix}{idx:05d}"
    r = await client.post(
        f"{API}/users/register/",
        json={
            "username": username,
            "email": f"{username}@loadtest.local",
            "password": PASSWORD,
            "password_repeat": PASSWORD,
        },
    )
    if r.status_code not in (201, 409):  # 409 = уже создан прошлым запуском
        raise RuntimeError(f"register {username}: {r.status_code} {r.text[:300]}")

    r = await client.post(
        f"{API}/auth/login/",
        data={
            "username": username,
            "password": PASSWORD,
            "device_id": f"loadtest-{username}",
            "platform": "loadtest",
            "device_name": "k6",
        },
    )
    if r.status_code != 200:
        raise RuntimeError(f"login {username}: {r.status_code} {r.text[:300]}")
    token = r.json()["access_token"]

    r = await client.get(f"{API}/users/me/", headers={"Authorization": f"Bearer {token}"})
    if r.status_code != 200:
        raise RuntimeError(f"me {username}: {r.status_code} {r.text[:300]}")
    return {"id": r.json()["id"], "username": username, "token": token, "chat_ids": []}


async def create_direct(client: httpx.AsyncClient, a: dict, b: dict) -> str:
    r = await client.post(
        f"{API}/chats/",
        json={"chat_type": "direct", "member_ids": [b["id"]]},
        headers={"Authorization": f"Bearer {a['token']}"},
    )
    if r.status_code not in (200, 201):
        raise RuntimeError(f"create chat {a['username']}->{b['username']}: {r.status_code} {r.text[:300]}")
    return r.json()["id"]


async def fill_chat(client: httpx.AsyncClient, chat_id: str, a: dict, b: dict, n: int) -> None:
    for i in range(n):
        author = a if i % 2 == 0 else b
        r = await client.post(
            f"{API}/chats/{chat_id}/messages/",
            json={"content": rnd_text(), "message_type": "text"},
            headers={"Authorization": f"Bearer {author['token']}"},
        )
        if r.status_code != 201:
            raise RuntimeError(f"send message to {chat_id}: {r.status_code} {r.text[:300]}")


async def gather_limited(coros, limit: int):
    sem = asyncio.Semaphore(limit)

    async def run(c):
        async with sem:
            return await c

    return await asyncio.gather(*(run(c) for c in coros))


async def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--base-url", default="http://localhost:8000")
    p.add_argument("--users", type=int, default=200, help="чётное число")
    p.add_argument("--messages", type=int, default=50, help="сообщений на чат")
    p.add_argument("--prefix", default="lt_user_")
    p.add_argument("--concurrency", type=int, default=20)
    args = p.parse_args()

    async with httpx.AsyncClient(base_url=args.base_url, timeout=30) as client:
        r = await client.get("/health")
        print(f"health: {r.status_code}")

        print(f"users: registering/logging in {args.users} ...")
        users = await gather_limited(
            [ensure_user(client, i, args.prefix) for i in range(args.users)], args.concurrency
        )

        pairs = [(users[i], users[i + 1]) for i in range(0, len(users) - 1, 2)]
        print(f"chats: creating {len(pairs)} direct chats ...")
        chat_ids = await gather_limited([create_direct(client, a, b) for a, b in pairs], args.concurrency)
        for (a, b), chat_id in zip(pairs, chat_ids):
            a["chat_ids"].append(chat_id)
            b["chat_ids"].append(chat_id)

        print(f"messages: {args.messages} per chat ...")
        await gather_limited(
            [fill_chat(client, cid, a, b, args.messages) for (a, b), cid in zip(pairs, chat_ids)],
            args.concurrency,
        )

    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(users, indent=1))
    print(f"ok -> {OUT} ({len(users)} users, {len(chat_ids)} chats)")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except RuntimeError as e:
        print(f"FAILED: {e}", file=sys.stderr)
        sys.exit(1)
