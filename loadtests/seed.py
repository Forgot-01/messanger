
"""Подготовка данных для нагрузочного теста.

Создаёт пользователей через публичный API, авторизует их,
создаёт direct-чаты парами и заполняет сообщения.

Результат: loadtests/data/users.json

Важно:
    RATE_LIMITER_ENABLED=False
    ACCESS_TOKEN_EXPIRE_MINUTES=240
"""

import argparse
import asyncio
import json
import random
import string
import sys
from pathlib import Path
from typing import Callable, Awaitable, TypeVar

import httpx

API = "/api/v1"
PASSWORD = "LoadTest_Passw0rd!"
OUT = Path(__file__).parent / "data" / "users.json"

T = TypeVar("T")
R = TypeVar("R")


def rnd_text(n: int = 40) -> str:
    return "".join(
        random.choices(string.ascii_letters + "     ", k=n)
    ).strip() or "hello"


async def gather_limited(
    items: list[T],
    worker: Callable[[T], Awaitable[R]],
    limit: int,
) -> list[R]:
    """Выполняет задачи пакетами, не создавая тысячи ожидающих корутин."""

    if limit < 1:
        raise ValueError("concurrency должен быть больше 0")

    results = []

    for start in range(0, len(items), limit):
        batch = items[start:start + limit]

        batch_results = await asyncio.gather(
            *(worker(item) for item in batch),
            return_exceptions=True,
        )

        errors = [
            result for result in batch_results
            if isinstance(result, BaseException)
        ]

        if errors:
            raise RuntimeError(
                f"Ошибка выполнения задачи: {errors[0]}"
            ) from errors[0]

        results.extend(batch_results)

        print(
            f"progress: {min(start + len(batch), len(items))}/{len(items)}",
            end="\r",
            flush=True,
        )

    if items:
        print()

    return results


async def ensure_user(
    client: httpx.AsyncClient,
    idx: int,
    prefix: str,
) -> dict:
    username = f"{prefix}{idx:05d}"
    email = f"{username}@loadtest.com"

    # 1. Регистрация
    r = await client.post(
        f"{API}/users/register/",
        json={
            "username": username,
            "email": email,
            "password": PASSWORD,
            "password_repeat": PASSWORD,
        },
    )

    if r.status_code not in (201, 409):
        raise RuntimeError(
            f"register {username}: {r.status_code} {r.text[:500]}"
        )

    created = r.status_code == 201

    # 2. Авторизация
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
        if not created:
            raise RuntimeError(
                f"Пользователь {username} уже существует (409), "
                f"но авторизация с тестовым паролем не прошла. "
                f"HTTP {r.status_code}: {r.text[:300]}. "
                f"Используй новый prefix или восстанови доступ "
                f"к этому аккаунту."
            )

        raise RuntimeError(
            f"login {username}: {r.status_code} {r.text[:500]}"
        )

    try:
        token = r.json()["access_token"]
    except (ValueError, KeyError) as exc:
        raise RuntimeError(
            f"Некорректный ответ login для {username}: {r.text[:300]}"
        ) from exc

    # 3. Получение профиля
    r = await client.get(
        f"{API}/users/me/",
        headers={"Authorization": f"Bearer {token}"},
    )

    if r.status_code != 200:
        raise RuntimeError(
            f"me {username}: {r.status_code} {r.text[:500]}"
        )

    try:
        user_id = r.json()["id"]
    except (ValueError, KeyError) as exc:
        raise RuntimeError(
            f"Некорректный ответ /users/me/ для {username}"
        ) from exc

    return {
        "id": user_id,
        "username": username,
        "token": token,
        "chat_ids": [],
    }


async def create_direct(
    client: httpx.AsyncClient,
    pair: tuple[dict, dict],
) -> str:
    a, b = pair

    r = await client.post(
        f"{API}/chats/",
        json={
            "chat_type": "direct",
            "member_ids": [b["id"]],
        },
        headers={
            "Authorization": f"Bearer {a['token']}"
        },
    )

    if r.status_code not in (200, 201):
        raise RuntimeError(
            f"create chat {a['username']} -> {b['username']}: "
            f"{r.status_code} {r.text[:500]}"
        )

    try:
        return r.json()["id"]
    except (ValueError, KeyError) as exc:
        raise RuntimeError(
            f"Некорректный ответ при создании чата: {r.text[:300]}"
        ) from exc


async def fill_chat(
    client: httpx.AsyncClient,
    item: tuple[str, dict, dict, int],
) -> None:
    chat_id, a, b, count = item

    for i in range(count):
        author = a if i % 2 == 0 else b

        r = await client.post(
            f"{API}/chats/{chat_id}/messages/",
            json={
                "content": rnd_text(),
                "message_type": "text",
            },
            headers={
                "Authorization": f"Bearer {author['token']}"
            },
        )

        if r.status_code != 201:
            raise RuntimeError(
                f"send message to chat {chat_id}: "
                f"{r.status_code} {r.text[:500]}"
            )


def save_users(users: list[dict]) -> None:
    """Атомарная запись JSON с ограниченными правами доступа."""

    OUT.parent.mkdir(parents=True, exist_ok=True)

    temp = OUT.with_name(OUT.name + ".tmp")

    try:
        temp.write_text(
            json.dumps(users, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
        temp.chmod(0o600)
        temp.replace(OUT)
    finally:
        if temp.exists():
            temp.unlink()


async def main() -> None:
    parser = argparse.ArgumentParser(
        description="Генератор тестовых данных для k6"
    )

    parser.add_argument(
        "--base-url",
        default="http://localhost:8000",
    )
    parser.add_argument(
        "--users",
        type=int,
        default=200,
    )
    parser.add_argument(
        "--messages",
        type=int,
        default=50,
    )
    parser.add_argument(
        "--prefix",
        default="lt-user-",
    )
    parser.add_argument(
        "--concurrency",
        type=int,
        default=10,
    )

    args = parser.parse_args()

    # Проверки аргументов
    if args.users < 2 or args.users % 2 != 0:
        parser.error("--users должен быть чётным числом >= 2")

    if args.messages < 0:
        parser.error("--messages не может быть отрицательным")

    if args.concurrency < 1:
        parser.error("--concurrency должен быть >= 1")

    if not args.prefix or any(
        c not in string.ascii_letters + string.digits + " ,.'-"
        for c in args.prefix
    ):
        parser.error(
            "--prefix содержит недопустимые символы username"
        )

    if len(args.prefix) + 5 > 50:
        parser.error("--prefix слишком длинный")

    limits = httpx.Limits(
        max_connections=args.concurrency,
        max_keepalive_connections=args.concurrency,
    )

    timeout = httpx.Timeout(30.0)

    async with httpx.AsyncClient(
        base_url=args.base_url.rstrip("/"),
        timeout=timeout,
        limits=limits,
    ) as client:

        # Проверка API
        print("Checking API...")

        r = await client.get("/health")

        if r.status_code != 200:
            raise RuntimeError(
                f"API health check failed: {r.status_code} {r.text[:300]}"
            )

        print("health: OK")

        # Создание пользователей
        print(f"\nRegistering/logging in {args.users} users...")

        indexes = list(range(args.users))

        users = await gather_limited(
            indexes,
            lambda i: ensure_user(client, i, args.prefix),
            args.concurrency,
        )

        print(f"users: {len(users)}")

        # Создание пар
        pairs = [
            (users[i], users[i + 1])
            for i in range(0, len(users), 2)
        ]

        print(f"\nCreating {len(pairs)} direct chats...")

        chat_ids = await gather_limited(
            pairs,
            lambda pair: create_direct(client, pair),
            args.concurrency,
        )

        for (a, b), chat_id in zip(pairs, chat_ids):
            a["chat_ids"].append(chat_id)
            b["chat_ids"].append(chat_id)

        print(f"chats: {len(chat_ids)}")

        # Заполнение сообщений
        if args.messages > 0:
            print(
                f"\nSending {args.messages} messages "
                f"to each of {len(chat_ids)} chats..."
            )

            jobs = [
                (chat_id, a, b, args.messages)
                for (a, b), chat_id in zip(pairs, chat_ids)
            ]

            await gather_limited(
                jobs,
                lambda job: fill_chat(client, job),
                args.concurrency,
            )

        total_messages = len(chat_ids) * args.messages

        # Сохранение
        save_users(users)

    print("\n" + "=" * 45)
    print("SEED COMPLETED SUCCESSFULLY")
    print("=" * 45)
    print(f"Users:    {len(users)}")
    print(f"Chats:    {len(chat_ids)}")
    print(f"Messages: {total_messages}")
    print(f"Output:   {OUT}")
    print("=" * 45)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\nInterrupted by user", file=sys.stderr)
        sys.exit(130)
    except Exception as exc:
        print(
            f"\nFAILED: {exc}",
            file=sys.stderr,
        )
        sys.exit(1)
