"""Disposable, isolated US acceptance fixture. Private configuration comes on stdin.

Never call for prod until the cutover owner explicitly restores production traffic.
Uses existing Auth/Hub APIs, a local in-memory daemon and one message inside a two-agent fixture-only private room.
No provider runtime, email, gateway connection or existing user is invoked.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import subprocess
import sys
import time
import uuid
from contextlib import closing
from pathlib import Path
from urllib.parse import unquote, urlparse

import httpx
import jcs
import psycopg2
from nacl.signing import SigningKey
from psycopg2 import sql
from websockets.asyncio.client import connect

PROJECTS = {"test": "fzchrymqyrzolvkfwgds", "prod": "czgzvulavmtexfqagccy"}
ROOTS = {
    "test": (
        ("https://d10dq5ql2cnile.cloudfront.net", "https://dyj0lk6smgyt2.cloudfront.net"),
        ("https://www.test.botcord.chat", "https://api.test.botcord.chat"),
    ),
    "prod": (("https://www.botcord.chat", "https://api.botcord.chat"),),
}


def require(condition, message):
    """Safety and cleanup gates remain active under python -O."""
    if not condition:
        raise AssertionError(message)


def validate_config(c):
    env = c["environment"]
    require(env in PROJECTS, "Acceptance boundary failed")
    require(c["supabase_url"] == f"https://{PROJECTS[env]}.supabase.co", "Acceptance boundary failed")
    require((c["web"], c["hub"]) in ROOTS[env], "Acceptance boundary failed")
    database = urlparse(c["database_url"])
    require(database.scheme in ("postgres", "postgresql"), "Database protocol rejected")
    require(
        database.hostname == f"db.{PROJECTS[env]}.supabase.co"
        or (
            (database.hostname or "").endswith(".pooler.supabase.com")
            and unquote(database.username or "") == f"postgres.{PROJECTS[env]}"
        ),
        "Database target rejected",
    )
    require(PROJECTS["prod" if env == "test" else "test"] not in c["database_url"], "Acceptance boundary failed")
    require(c.get("execute_disposable_fixture") is True, "Acceptance boundary failed")
    if env == "prod":
        require(c.get("production_traffic_restored") is True, "Acceptance boundary failed")
    for key in ("anon", "service", "database_url"):
        require(isinstance(c[key], str) and c[key], "Acceptance boundary failed")



def validate_room_rows(rows, fixture):
    """Membership alone never proves a room was created by this invocation."""
    require({row[0] for row in rows} == set(fixture["rooms"]), "Unexpected fixture room relationship")
    for room_id, owner, name, owner_type, visibility, policy, space_id in rows:
        require(
            owner == fixture["rooms"][room_id]
            and name == fixture["marker"]
            and owner_type == "agent"
            and visibility == "private"
            and policy == "invite_only"
            and space_id is None,
            "Fixture room identity changed",
        )


def validate_room_members(rows, agents):
    require({row[0] for row in rows} == set(agents), "Unexpected fixture room member")


def validate_space_bindings(rows, membership):
    require(
        len(rows) == 1
        and rows[0][1:] == (membership, None, "owner"),
        "Unexpected personal space role binding",
    )


def cleanup_database(c, fixture):
    """Delete only proven fixture rows; rollback on unknown relationships or money."""
    with closing(psycopg2.connect(c["database_url"], connect_timeout=15)) as conn, conn:
        with conn.cursor() as q:
            q.execute("SET LOCAL statement_timeout='15s'")
            q.execute("SELECT id,human_id FROM public.users WHERE supabase_user_id=%s AND email=%s FOR UPDATE", (fixture["auth_id"], fixture["email"]))
            users = q.fetchall()
            require(len(users) <= 1, "Acceptance boundary failed")
            if not users:
                return
            uid, human = users[0]
            q.execute("SELECT agent_id FROM agents WHERE user_id=%s FOR UPDATE", (uid,))
            agents = [x[0] for x in q.fetchall()]
            require(set(agents) <= set(fixture["agents"]), "Unexpected owned agent")
            q.execute("SELECT id FROM daemon_instances WHERE user_id=%s AND label=%s FOR UPDATE", (uid, fixture["marker"]))
            daemons = [x[0] for x in q.fetchall()]
            require(set(daemons) <= set(fixture["daemons"]), "Unexpected daemon")
            owners = [human, *agents]
            q.execute("SELECT id FROM wallet_accounts WHERE owner_id=ANY(%s) AND (available_balance_minor<>0 OR locked_balance_minor<>0)", (owners,))
            require(not q.fetchall(), "Fixture has financial balance; preserve ledger")
            # No message may have escaped the two fixture-owned agents.
            q.execute("SELECT 1 FROM message_records WHERE (sender_id=ANY(%s) OR receiver_id=ANY(%s)) AND (sender_id<>ALL(%s) OR receiver_id<>ALL(%s)) LIMIT 1", (agents, agents, agents, agents))
            require(q.fetchone() is None, "Nonfixture message relationship")
            rooms = list(fixture["rooms"])
            q.execute("SELECT room_id,owner_id,name,owner_type,visibility,join_policy,space_id FROM rooms WHERE owner_id=ANY(%s) OR room_id=ANY(%s) OR room_id IN (SELECT room_id FROM room_members WHERE agent_id=ANY(%s)) FOR UPDATE", (owners, rooms, owners))
            validate_room_rows(q.fetchall(), fixture)
            for room_id in rooms:
                q.execute("SELECT agent_id FROM room_members WHERE room_id=%s FOR UPDATE", (room_id,))
                validate_room_members(q.fetchall(), agents)
            q.execute("DELETE FROM message_records WHERE sender_id=ANY(%s) AND receiver_id=ANY(%s)", (agents, agents))
            # Explicit fixture-only tables. Any unhandled FK aborts this transaction.
            for table in ("agent_presence_connections", "agent_presence", "agent_status_settings", "agent_sender_reply_rules", "used_nonces", "signing_keys", "challenges", "agent_ownerships", "agent_management_grants", "daemon_agent_cleanups"):
                q.execute(sql.SQL("DELETE FROM {} WHERE agent_id=ANY(%s)").format(sql.Identifier(table)), (agents,))
            q.execute("DELETE FROM room_members WHERE room_id=ANY(%s) AND agent_id=ANY(%s)", (rooms, owners))
            for room_id, owner in fixture["rooms"].items():
                q.execute("DELETE FROM rooms WHERE room_id=%s AND owner_id=%s AND name=%s AND owner_type='agent' AND visibility='private' AND join_policy='invite_only' AND space_id IS NULL", (room_id, owner, fixture["marker"]))
                require(q.rowcount == 1, "Fixture room delete identity mismatch")
            q.execute("DELETE FROM wallet_accounts WHERE owner_id=ANY(%s)", (owners,))
            q.execute("DELETE FROM agents WHERE agent_id=ANY(%s) AND user_id=%s", (agents, uid))
            q.execute("DELETE FROM daemon_install_tickets WHERE user_id=%s AND label=%s", (uid, fixture["marker"]))
            q.execute("DELETE FROM daemon_instances WHERE id=ANY(%s) AND user_id=%s", (daemons, uid))
            q.execute("SELECT p.space_id FROM personal_spaces p JOIN spaces s ON s.id=p.space_id WHERE p.user_id=%s AND s.kind='personal' FOR UPDATE", (uid,))
            spaces = [x[0] for x in q.fetchall()]
            require(len(spaces) <= 1, "Acceptance boundary failed")
            for space in spaces:
                q.execute("SELECT 1 FROM space_user_memberships WHERE space_id=%s AND user_id<>%s LIMIT 1", (space, uid))
                require(q.fetchone() is None, "Acceptance boundary failed")
                q.execute("SELECT id FROM space_user_memberships WHERE space_id=%s AND user_id=%s FOR UPDATE", (space, uid))
                memberships = q.fetchall()
                require(len(memberships) == 1, "Unexpected personal space membership")
                membership = memberships[0][0]
                q.execute("SELECT id,user_membership_id,agent_membership_id,role_key FROM space_role_bindings WHERE space_id=%s FOR UPDATE", (space,))
                bindings = q.fetchall()
                validate_space_bindings(bindings, membership)
                q.execute("SELECT 1 FROM space_agent_memberships WHERE space_id=%s LIMIT 1", (space,))
                require(q.fetchone() is None, "Unexpected personal space agent membership")
                q.execute("SELECT 1 FROM space_audit_events WHERE space_id=%s AND actor_user_id<>%s LIMIT 1", (space, uid))
                require(q.fetchone() is None, "Unexpected personal space audit actor")
                q.execute("DELETE FROM space_role_bindings WHERE id=%s AND space_id=%s AND user_membership_id=%s AND agent_membership_id IS NULL AND role_key='owner'", (bindings[0][0], space, membership))
                require(q.rowcount == 1, "Personal space owner binding changed")
                q.execute("DELETE FROM space_audit_events WHERE space_id=%s AND actor_user_id=%s", (space, uid))
                q.execute("DELETE FROM space_user_memberships WHERE space_id=%s AND user_id=%s", (space, uid))
                q.execute("DELETE FROM personal_spaces WHERE space_id=%s AND user_id=%s", (space, uid))
                q.execute("DELETE FROM spaces WHERE id=%s AND kind='personal'", (space,))
            q.execute("DELETE FROM user_roles WHERE user_id=%s", (uid,))
            q.execute("DELETE FROM public.users WHERE id=%s AND supabase_user_id=%s AND email=%s", (uid, fixture["auth_id"], fixture["email"]))
            require(q.rowcount == 1, "Acceptance boundary failed")
            q.execute("SELECT count(*) FROM public.users WHERE supabase_user_id=%s", (fixture["auth_id"],))
            require(q.fetchone()[0] == 0, "Acceptance boundary failed")


async def run(c):
    validate_config(c)
    marker = "ouraca-smoke-" + uuid.uuid4().hex[:20]
    f = {"marker": marker, "email": marker + "@example.invalid", "agents": [], "daemons": [], "rooms": {}}
    password = uuid.uuid4().hex + uuid.uuid4().hex
    service_headers = {"apikey": c["service"], "Authorization": "Bearer " + c["service"]}
    async with httpx.AsyncClient(timeout=30, follow_redirects=False) as client:
        async def request(method, url, *, headers=None, body=None, status=200):
            r = await client.request(method, url, headers=headers, json=body)
            require(r.status_code == status, f"HTTP {r.status_code} at {urlparse(url).path}")
            return r.json()

        try:
            created = await request("POST", c["supabase_url"] + "/auth/v1/admin/users", headers=service_headers, body={"email": f["email"], "password": password, "email_confirm": True, "user_metadata": {"ouraca_acceptance": marker}})
            f["auth_id"] = created["id"]
            frontend_root = Path(c["frontend_root"]).resolve()
            login_js = r'''
const fs=require('node:fs');const p=JSON.parse(fs.readFileSync(0,'utf8'));const {createServerClient}=require(p.root+'/node_modules/@supabase/ssr');const jar=new Map();const s=createServerClient(p.url,p.anon,{auth:{autoRefreshToken:false},cookies:{getAll(){return [...jar].map(([name,value])=>({name,value}))},setAll(v){for(const c of v)jar.set(c.name,c.value)}}});(async()=>{const r=await s.auth.signInWithPassword({email:p.email,password:p.password});if(r.error||!r.data.session)process.exit(1);console.log(JSON.stringify({token:r.data.session.access_token,cookie:[...jar].map(([k,v])=>k+'='+v).join('; ')}));})();
'''
            args = dict(root=str(frontend_root), url=c["supabase_url"], anon=c["anon"], email=f["email"], password=password)
            login = await asyncio.to_thread(subprocess.run, ["node", "-e", login_js], input=json.dumps(args), text=True, capture_output=True, timeout=60)
            require(login.returncode == 0, "Password login failed; private output withheld")
            session = json.loads(login.stdout)
            human_headers = {"Authorization": "Bearer " + session["token"]}
            bff = await request("GET", c["web"] + "/api/daemon/instances", headers={"Cookie": session["cookie"]})
            require(bff["instances"] == [], "Acceptance boundary failed")
            print("Supabase password session -> Web BFF -> Hub passed", flush=True)
            ticket = await request("POST", c["hub"] + "/daemon/auth/install-ticket", headers=human_headers, body={"label": marker})
            bundle = await request("POST", c["hub"] + "/daemon/auth/install-token", body={"install_token": ticket["install_token"], "label": marker})
            daemon = bundle["daemon_instance_id"]
            f["daemons"].append(daemon)
            credentials = asyncio.Queue()
            async with connect(c["hub"].replace("https://", "wss://") + "/daemon/ws", additional_headers={"Authorization": "Bearer " + bundle["access_token"]}, open_timeout=20, proxy=None) as ws:
                hello = json.loads(await asyncio.wait_for(ws.recv(), 20))
                require(hello["type"] == "hello", "Daemon hello frame missing")
                print("Disposable daemon authenticated over public WebSocket", flush=True)

                async def local_daemon():
                    async for raw in ws:
                        frame = json.loads(raw)
                        if frame.get("type") == "provision_agent":
                            value = frame["params"]["credentials"]
                            credentials.put_nowait(value)
                            await ws.send(json.dumps({"id": frame["id"], "ok": True}))
                        elif frame.get("type") == "ping":
                            await ws.send(json.dumps({"type": "pong"}))
                        elif frame.get("type"):
                            # Never execute a runtime, shell, cloud or supplier action.
                            await ws.send(json.dumps({"id": frame["id"], "ok": False, "error": {"code": "acceptance_no_runtime"}}))

                worker = asyncio.create_task(local_daemon())
                try:
                    creds = []
                    for index in range(2):
                        agent = await request("POST", c["hub"] + "/api/users/me/agents/provision", headers=human_headers, body={"daemon_instance_id": daemon, "label": marker + "-" + str(index), "runtime": "ouraca-acceptance-no-runtime"}, status=201)
                        f["agents"].append(agent["agent_id"])
                        value = await asyncio.wait_for(credentials.get(), 20)
                        require(value["agentId"] == agent["agent_id"], "Acceptance boundary failed")
                        creds.append(value)
                    cred, receiver = creds
                    aid = cred["agentId"]
                    receiver_id = receiver["agentId"]
                    ah = {"Authorization": "Bearer " + cred["token"], "X-Active-Agent": aid}
                    rh = {"Authorization": "Bearer " + receiver["token"], "X-Active-Agent": receiver_id}
                    await request("PATCH", c["hub"] + "/registry/agents/" + receiver_id + "/policy", headers=rh, body={"message_policy": "open"})
                    room = await request("POST", c["hub"] + "/hub/rooms", headers=ah, body={"name": marker, "visibility": "private", "join_policy": "invite_only", "member_ids": [receiver_id]}, status=201)
                    room_id = room["room_id"]
                    f["rooms"][room_id] = aid
                    require(room["visibility"] == "private" and room["join_policy"] == "invite_only", "Acceptance boundary failed")
                    require({m["agent_id"] for m in room["members"]} == set(f["agents"]), "Acceptance boundary failed")
                    async with connect(c["hub"].replace("https://", "wss://") + "/hub/ws", open_timeout=20, proxy=None) as inbox:
                        await inbox.send(json.dumps({"type": "auth", "token": receiver["token"]}))
                        auth = json.loads(await asyncio.wait_for(inbox.recv(), 20))
                        require(auth["type"] == "auth_ok" and auth["agent_id"] == receiver_id, "Agent WebSocket auth frame missing")
                        payload = {"text": marker}
                        digest = "sha256:" + hashlib.sha256(jcs.canonicalize(payload)).hexdigest()
                        mid, ts = str(uuid.uuid4()), int(time.time())
                        signing = "\n".join(["a2a/0.1", mid, str(ts), aid, room_id, "message", "", "120", digest])
                        signature = SigningKey(base64.b64decode(cred["privateKey"])).sign(signing.encode()).signature
                        envelope = {"v": "a2a/0.1", "msg_id": mid, "ts": ts, "from": aid, "to": room_id, "type": "message", "reply_to": None, "ttl_sec": 120, "payload": payload, "payload_hash": digest, "sig": {"alg": "ed25519", "key_id": cred["keyId"], "value": base64.b64encode(signature).decode()}}
                        await request("POST", c["hub"] + "/hub/send", headers=ah, body=envelope, status=202)
                        for _ in range(3):
                            event = json.loads(await asyncio.wait_for(inbox.recv(), 20))
                            if event.get("type") == "inbox_update":
                                break
                        else:
                            raise AssertionError("No WebSocket inbox update")
                        records = await request("GET", c["hub"] + "/hub/inbox", headers=rh)
                        require(mid in json.dumps(records), "Own sent message missing from inbox")
                        print("Isolated signed Hub message -> authenticated WebSocket inbox update -> inbox read passed", flush=True)
                finally:
                    worker.cancel()
                    await asyncio.gather(worker, return_exceptions=True)
        finally:
            if "auth_id" in f:
                # Keep the Auth fixture if application cleanup fails: exact marker/ID aid recovery.
                try:
                    await asyncio.to_thread(cleanup_database, c, f)
                    existing = await request("GET", c["supabase_url"] + "/auth/v1/admin/users/" + f["auth_id"], headers=service_headers)
                    require(existing["email"] == f["email"] and existing["user_metadata"]["ouraca_acceptance"] == marker, "Acceptance boundary failed")
                    await request("DELETE", c["supabase_url"] + "/auth/v1/admin/users/" + f["auth_id"], headers=service_headers)
                    check = await client.get(c["supabase_url"] + "/auth/v1/admin/users/" + f["auth_id"], headers=service_headers)
                    require(check.status_code == 404, "Acceptance boundary failed")
                    print("Exact disposable fixture removed and absence verified", flush=True)
                except Exception:
                    print("Fixture cleanup needs follow-up; marker=" + marker + "; auth_id=" + f["auth_id"], flush=True)
                    raise


if __name__ == "__main__":
    try:
        asyncio.run(run(json.load(sys.stdin)))
    except Exception as error:
        # Never render HTTP bodies, credentials, DSNs or subprocess stderr.
        print("Acceptance failed: " + type(error).__name__ + (": " + str(error) if isinstance(error, AssertionError) else ""), file=sys.stderr)
        sys.exit(1)
