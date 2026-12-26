# Parley API

Django 5 + Channels. REST for accounts and rooms, a WebSocket per room for
presence, chat and WebRTC signaling. Media flows browser-to-browser (full mesh).

## Run locally (no Postgres/Redis needed)

```powershell
uv venv .venv -p 3.12
uv pip install -p .venv -r requirements.txt
.venv\Scripts\python manage.py migrate
.venv\Scripts\python manage.py seed_demo     # demo users, languages, a live room
.venv\Scripts\python manage.py runserver 127.0.0.1:8000
```

`runserver` serves ASGI through Daphne, so WebSockets work. OTP emails print to
this console. See `.env.example` to switch on Postgres, Redis, SMTP, TURN, etc.

## Layout

```
config/            settings, urls, asgi, celery
apps/users/        accounts, auth cookies, profiles, follows, DMs, notifications
apps/rooms/        rooms REST + RoomConsumer (signaling) + services.py (membership logic)
apps/moderation/   admin API (app label kept as "adminapp" for migrations)
```

## Room socket protocol

`ws://<host>/ws/room/<id>/` (auth: `access_token` cookie, or `?token=`)

| client → server | server → client |
| --- | --- |
| `signal {to, data}` | `welcome {self, participants, ice_servers}` |
| `media {audio, video}` | `peer_joined` / `peer_left` / `host_changed` |
| `hand {raised}` | `signal {from, data}` |
| `chat {message}` | `media`, `hand`, `chat`, `reaction`, `screen` |
| `reaction {emoji}`, `screen {sharing}`, `ping` | `room_ended`, `replaced`, `error {code}` |

## Calls across networks (TURN)

Calls connect peer to peer. When two people can't reach each other directly
(mobile data, office firewalls, strict NATs), media goes through a TURN relay.
The backend gives each user a TURN login that expires after `TURN_TTL`
seconds, in coturn's `use-auth-secret` format, through the room `welcome`
message and `GET /api/rooms/ice-servers/`.

**Local:** run `npm run turn` in the frontend repo, then in `.env`:

```
TURN_URL=turn:127.0.0.1:3478?transport=udp
TURN_SECRET=parley-local-turn-secret
```

Chrome ignores loopback TURN addresses, so for a real relayed call start the
relay on your Wi-Fi address and use that IP in `TURN_URL`:

```powershell
$env:TURN_HOST="192.168.1.20"; npm run turn
```

**Production:** run coturn with `deploy/coturn/turnserver.conf` and set
`TURN_URL` to its udp, tcp and `turns:...:443` addresses and `TURN_SECRET` to
its `static-auth-secret`.

## Tests

```powershell
.venv\Scripts\python manage.py test apps.rooms
```
