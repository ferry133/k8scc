#!/usr/bin/env python3
"""Controls for what this repo added to the two chamber tools (openspec
im-chamber-client tasks 2.3 and 2.5, k8scc#70):

  chamber           CHAMBER_URL=unix:<path> speaks to a Unix socket and carries
                    no credential
  directive-verify  CHAMBER_SIGNERS_DIR names the signer directory;
                    CHAMBER_TRANSCRIPTS=off answers 2 to every pointer without
                    looking for a file

The fake server answers the same two paths over TCP and over a Unix socket and
records the headers it was sent. Every negative cell has a positive control
that shares the property under test. A missing ssh-keygen is "cannot measure"
and fails the run.

Run: python3 test/test_chamber_tools.py   (from the repo root; also runs in CI)
Exit 0 all matched, 1 mismatch or cannot measure.
"""
import http.server, json, os, shutil, socket, socketserver, subprocess, sys, tempfile, threading, urllib.parse

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CLIENT = os.path.join(ROOT, "chamber", "chamber")
VERIFY = os.path.join(ROOT, "chamber", "directive-verify")
VEC = os.path.join(ROOT, "test", "chamber-vectors", "sk-ecdsa")
# a short path: AF_UNIX paths are limited to about 100 bytes
T = tempfile.mkdtemp(prefix="cht", dir="/tmp")
res = []


def check(name, expect, got):
    ok = expect == got
    res.append(ok)
    print("%s %-74s expect %r  got %r" % ("ok  " if ok else "FAIL", name, expect, got))


class Handler(http.server.BaseHTTPRequestHandler):
    seen = []          # (transport, path, Authorization header or None)
    transport = "?"

    def do_GET(self):
        Handler.seen.append((self.server.transport, self.path, self.headers.get("Authorization")))
        if self.path == "/_matrix/client/v3/account/whoami":
            code, body = 200, {"user_id": "@t:fake"}
        elif self.path == "/_matrix/client/v3/joined_rooms":
            code, body = 403, {"errcode": "M_FORBIDDEN", "error": "no"}
        else:
            code, body = 404, {}
        raw = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def address_string(self):   # a Unix peer has no (host, port)
        return "peer"

    def log_message(self, *a):
        pass


class TCP(socketserver.TCPServer):
    transport = "tcp"
    allow_reuse_address = True


class Unix(socketserver.UnixStreamServer):
    transport = "unix"


tcp = TCP(("127.0.0.1", 0), Handler)
SOCK = os.path.join(T, "b.sock")
ux = Unix(SOCK, Handler)
for s in (tcp, ux):
    threading.Thread(target=s.serve_forever, daemon=True).start()
TCP_URL = "http://127.0.0.1:%d" % tcp.server_address[1]
open(os.path.join(T, "tok"), "w").write("the-credential\n")


def client(url, *args, tokfile=os.path.join(T, "tok"), signers_dir=None, stdin=None, env_extra=None):
    env = {"PATH": os.environ["PATH"], "HOME": T, "CHAMBER_URL": url, "CHAMBER_ACCOUNT": "t", "CHAMBER_TOKEN_FILE": tokfile}
    env.update(env_extra or {})
    if signers_dir is not None:
        env["CHAMBER_SIGNERS_DIR"] = signers_dir
    r = subprocess.run([sys.executable, "-I", CLIENT, *args], capture_output=True, env=env, cwd=T, timeout=60, input=stdin)
    return r.returncode, r.stdout.decode().strip(), r.stderr.decode()


def auth(transport):
    return [a for t, p, a in Handler.seen if t == transport]


print("chamber: the socket address (tasks 2.5)")
check("C1 over TCP: whoami (positive control)", (0, "@t:fake"), client(TCP_URL, "whoami")[:2])
check("C2 over TCP: the credential is sent", ["Bearer the-credential"], auth("tcp"))
check("C3 over the socket: whoami, the same answer", (0, "@t:fake"), client("unix:" + SOCK, "whoami")[:2])
check("C4 over the socket: no Authorization header", [None], auth("unix"))
missing = os.path.join(T, "no-such-token")
check("C5a over TCP: an unreadable credential file fails (control)", 1, client(TCP_URL, "whoami", tokfile=missing)[0])
check("C5b over the socket: the credential file is not read", 0, client("unix:" + SOCK, "whoami", tokfile=missing)[0])
check("C6a over TCP: a refusal is 1", 1, client(TCP_URL, "rooms")[0])
check("C6b over the socket: a refusal is 1", 1, client("unix:" + SOCK, "rooms")[0])
rc, o, e = client("unix:" + os.path.join(T, "absent.sock"), "whoami")
check("C7 no socket at that path: cannot measure, not failed", (2, True), (rc, "cannot reach the server" in e))
check("C8 unix: with no path is refused", 1, client("unix:", "whoami")[0])
check("C9 the credential is in no output", False, any("the-credential" in x for x in client(TCP_URL, "whoami")[1:] + client("unix:" + SOCK, "whoami")[1:]))


print("chamber: who a message names, and a room name that could not be read (k8scc#86)")
MP = "/_matrix/client/v3"


class Room(http.server.BaseHTTPRequestHandler):
    """A second fake: two rooms, three members, and it keeps what was sent."""
    sent = []                  # the content of every message put
    chunk = []                 # what /messages answers, newest first (dir=b)
    name_fault = None          # None | 404 ("no name", as the server says it) | "bare404" | 500 | "hangup" | "noname200"
    presence = {"@t:fake": "online", "@person:fake": "offline", "@fac:fake": "online"}
    events = {                 # what GET /event/<id> answers (k8scc#160)
        "$plainxxxxxxxx": {"event_id": "$plainxxxxxxxx", "content": {"body": "a request"}},
        "$inthreadxxxxx": {"event_id": "$inthreadxxxxx", "content": {"body": "reply in thread",
                           "m.relates_to": {"rel_type": "m.thread", "event_id": "$rootxxxxxxxxx", "is_falling_back": True,
                                            "m.in_reply_to": {"event_id": "$lastxxxxxxxxx"}}}},
        "$editxxxxxxxxx": {"event_id": "$editxxxxxxxxx", "content": {"body": "* fixed",
                           "m.relates_to": {"rel_type": "m.replace", "event_id": "$plainxxxxxxxx"}}},
    }

    def reply(self, code, body):
        raw = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        path = self.path.partition("?")[0]
        if path == MP + "/account/whoami":
            return self.reply(200, {"user_id": "@t:fake"})
        if path == MP + "/joined_rooms":
            return self.reply(200, {"joined_rooms": ["!a:fake", "!b:fake"]})
        if path.endswith("/state/m.room.name"):
            if "%21b" in path and Room.name_fault is not None:
                f = Room.name_fault
                if f == "hangup":
                    self.close_connection = True
                    return
                if f == "noname200":
                    return self.reply(200, {})
                if f == "bare404":
                    return self.reply(404, {})
                if f == 404:
                    return self.reply(404, {"errcode": "M_NOT_FOUND", "error": "Event not found."})
                return self.reply(f, {"errcode": "M_UNKNOWN", "error": "fault"})
            return self.reply(200, {"name": "room-a" if "%21a" in path else "room-b"})
        if path.endswith("/joined_members"):
            return self.reply(200, {"joined": {u: {} for u in Room.presence}})
        if "/presence/" in path:
            uid = urllib.parse.unquote(path.split("/")[-2])
            return self.reply(200, {"presence": Room.presence[uid]}) if uid in Room.presence else self.reply(404, {})
        if path.endswith("/messages"):
            return self.reply(200, {"chunk": list(Room.chunk)})
        if "/event/" in path:
            eid = urllib.parse.unquote(path.rsplit("/", 1)[-1])
            if eid in Room.events:
                return self.reply(200, Room.events[eid])
            if eid == "$hangupxxxxxxx":
                self.close_connection = True
                return
            return self.reply(404, {"errcode": "M_NOT_FOUND", "error": "Event not found"})
        return self.reply(418, {})

    def do_PUT(self):
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        if "/send/m.room.message/" in self.path:
            Room.sent.append(json.loads(body))
            return self.reply(200, {"event_id": "$e%d" % len(Room.sent)})
        return self.reply(418, {})

    def log_message(self, *a):
        pass


room = TCP(("127.0.0.1", 0), Room)
threading.Thread(target=room.serve_forever, daemon=True).start()
ROOM_URL = "http://127.0.0.1:%d" % room.server_address[1]


def last():
    return Room.sent[-1]["m.mentions"] if Room.sent else None


rc, o, e = client(ROOM_URL, "send", "room-a", "--to", "fac", "ack")
check("S1 control: one name ⇒ that one is named, 0 (online)", (0, {"user_ids": ["@fac:fake"]}), (rc, last()))
rc, o, e = client(ROOM_URL, "send", "room-a", "--to", "person", "blocked: a question")
check("S2 blocked to the person ⇒ the person is named, 3 (not online)", (3, {"user_ids": ["@person:fake"]}), (rc, last()))
check("S4 naming a person: no hint", False, "names nobody" in e)
n = len(Room.sent)
for bad in ("person,fac", "person,all", "nobody"):
    rc, o, e = client(ROOM_URL, "send", "room-a", "--to", bad, "x")
    check("S6 --to %r is not one member's name ⇒ 1 and nothing is sent" % bad, (1, 0), (rc, len(Room.sent) - n))
rc, o, e = client(ROOM_URL, "send", "room-a", "--to", "all", "blocked: who decides this?")
check("S8 blocked to all: sent as asked, to the room", (True, {"room": True}), (rc in (0, 3), last()))
check("S9 and one line says it is not marked as mentioning anyone", (1, 1, 0), (e.count("names nobody"), e.count("not marked as mentioning"), e.count("not notified")))
rc, o, e = client(ROOM_URL, "send", "room-a", "--to", "all", "report: done, nothing was blocked")
check("S10 control: another first word to all ⇒ no hint", (True, False), (last() == {"room": True}, "names nobody" in e))
rc, o, e = client(ROOM_URL, "send", "room-a", "--to", "all", "blockedness is a word")
check("S11 control: the first word has to be blocked itself", False, "names nobody" in e)

print("chamber send --reply-to: a target inside a thread (k8scc#160)")
rel = lambda: Room.sent[-1].get("m.relates_to")
rc, o, e = client(ROOM_URL, "send", "room-a", "--to", "fac", "--reply-to", "$plainxxxxxxxx", "ack")
check("RT1 control: a target with no relation ⇒ a thread under it, as before", (0, {"rel_type": "m.thread", "event_id": "$plainxxxxxxxx"}), (rc, rel()))
rc, o, e = client(ROOM_URL, "send", "room-a", "--to", "fac", "--reply-to", "$inthreadxxxxx", "ack")
check("RT2 a target inside a thread ⇒ into that thread (its root), replying to the target, not a fallback",
      (0, {"rel_type": "m.thread", "event_id": "$rootxxxxxxxxx", "is_falling_back": False, "m.in_reply_to": {"event_id": "$inthreadxxxxx"}}), (rc, rel()))
rc, o, e = client(ROOM_URL, "send", "room-a", "--to", "fac", "--reply-to", "$editxxxxxxxxx", "ack")
check("RT3 a target with another relation ⇒ a plain reply, no thread", (0, {"m.in_reply_to": {"event_id": "$editxxxxxxxxx"}}), (rc, rel()))
n = len(Room.sent)
rc, o, e = client(ROOM_URL, "send", "room-a", "--to", "fac", "--reply-to", "$nonexistentxx", "ack")
check("RT4 a target the server does not have ⇒ 1, nothing sent", (1, 0, True), (rc, len(Room.sent) - n, "could not be read" in e))
rc, o, e = client(ROOM_URL, "send", "room-a", "--to", "fac", "--reply-to", "$hangupxxxxxxx", "ack")
check("RT5 the target cannot be fetched (connection dropped) ⇒ 2, nothing sent", (2, 0), (rc, len(Room.sent) - n))

SG = os.path.join(T, "sg")
os.mkdir(SG)


def signers(text):
    f = os.path.join(SG, "allowed_signers")
    if text is None:
        if os.path.exists(f):
            os.remove(f)
    else:
        open(f, "w").write(text)


def members_of(room_name, sdir=SG):
    env = {"PATH": os.environ["PATH"], "HOME": T, "CHAMBER_URL": ROOM_URL, "CHAMBER_ACCOUNT": "t",
           "CHAMBER_TOKEN_FILE": os.path.join(T, "tok")}
    if sdir is not None:
        env["CHAMBER_SIGNERS_DIR"] = sdir
    r = subprocess.run([sys.executable, "-I", CLIENT, "members", room_name], capture_output=True, env=env, cwd=T, timeout=60)
    return r.returncode, r.stdout.decode().splitlines(), r.stderr.decode()


ALL3 = ["@fac:fake online", "@person:fake offline", "@t:fake online (you)"]
signers("# people\nperson,other namespaces=\"chamber-directive\" ssh-ed25519 AAAA\n\n")
rc, o, e = members_of("room-a")
check("M1 a member whose name is on the signer list is marked, the others are not",
      (0, ["@fac:fake online", "@person:fake offline person", "@t:fake online (you)"], ""), (rc, o, e))
signers("someone-else,fac ssh-ed25519 AAAA\n")
check("M1b a name that is not the first on its line counts too", "@fac:fake online person", members_of("room-a")[1][0])
signers("someone-else ssh-ed25519 AAAA\n")
rc, o, e = members_of("room-a")
check("M2 the list names nobody in this room ⇒ 0, nobody marked, and it says so", (0, ALL3, True), (rc, o, "no account in this room is on the signer list" in e))
signers("# person ssh-ed25519 AAAA\n")
rc, o, e = members_of("room-a")
check("M3 an empty list (a comment is not an entry) ⇒ 2: who is a person is not known", (2, ALL3, True), (rc, o, "is empty" in e))
signers(None)
rc, o, e = members_of("room-a")
check("M4 no list ⇒ 2, the members still listed, nobody marked", (2, ALL3, True), (rc, o, "absent or unreadable" in e))
signers("fa ssh-ed25519 AAAA\n")
check("M5 a name that is only the beginning of an account's marks nobody", ALL3, members_of("room-a")[1])
os.makedirs(os.path.join(T, ".claude", "chamber"))
open(os.path.join(T, ".claude", "chamber", "allowed_signers"), "w").write("fac ssh-ed25519 AAAA\n")
check("M6 without the variable the home list is the one read (the verifier's default)",
      ["@fac:fake online person", "@person:fake offline", "@t:fake online (you)"], members_of("room-a", sdir=None)[1])
shutil.rmtree(os.path.join(T, ".claude"))
check("M7 members of a room the caller is not in ⇒ 1", 1, members_of("elsewhere")[0])

print("chamber send: a blocked question to a person carries the chamber-sign link (k8scc#162)")
import re
LINK = re.compile(r"chambersign://request\?n=([A-Za-z0-9_-]{8,64})(?![A-Za-z0-9_-])")
signers("person ssh-ed25519 AAAA\n")


def sent_body(*args, sdir=SG, stdin=None, env_extra=None):
    n = len(Room.sent)
    rc, o, e = client(ROOM_URL, "send", "room-a", *args, signers_dir=sdir, stdin=stdin, env_extra=env_extra)
    return rc, (Room.sent[-1]["body"] if len(Room.sent) > n else None), e


Q = "blocked: may I delete httproute echo-ext? (request $req1aaaaaaaaa)"
rc, b, e = sent_body("--to", "person", Q)
check("L1 blocked to a person ⇒ the text, then one last line with one link", (3, True, 1, True),
      (rc, b.startswith(Q + "\n在 chamber-sign 開啟： chambersign://request?n="), len(LINK.findall(b)), bool(LINK.findall(b)) and b.endswith(LINK.findall(b)[-1])))
check("L1b the line names the link on stderr", True, "added the chamber-sign link" in e)
b2 = sent_body("--to", "@person:fake", Q)[1]
check("L2 two sends (the second by full id) ⇒ two different nonces", (1, 1, True), (len(LINK.findall(b)), len(LINK.findall(b2)), LINK.findall(b) != LINK.findall(b2)))
check("L2b the nonce is 16 hex digits, so it never ends in - or _ (#163)", [True, True], [bool(re.fullmatch(r"[0-9a-f]{16}", x)) for x in LINK.findall(b) + LINK.findall(b2)])
has = "blocked: sign this\nchambersign://request?n=abcDEF12_-\n"
check("L3 the text already has a link ⇒ sent as it came", has, sent_body("--to", "person", has)[1])
for lab, bad, why in (("b", "chambersign://request?n=short7x", "a nonce of 7"), ("c", "chambersign://requests", "the old fixed link"),
                 ("d", "chambersign://request?n=" + "a" * 65, "a nonce of 65 (the next character is the nonce's own)")):
    b = sent_body("--to", "person", "blocked: x " + bad)[1]
    check("L3%s control: %s is not a link ⇒ one is added" % (lab, why), 1, len(LINK.findall(b)))
check("L3e a text ending in a newline gets no empty line", "blocked: x\n在 chamber-sign 開啟： ", sent_body("--to", "person", "blocked: x\n")[1][:len("blocked: x\n在 chamber-sign 開啟： ")])
for args, why in ((("--to", "fac", Q), "blocked to an agent"), (("--to", "person", "report: done"), "another first word to the person"),
                  (("--to", "person", "blockedness is a word"), "the first word has to be blocked itself"),
                  (("--to", "all", Q), "blocked to all")):
    rc, b, e = sent_body(*args)
    check("L4 %s ⇒ the body is the text, byte for byte" % why, (args[-1], False), (b, "chamber-sign link" in e))
D = "chamber-directive v1\nto: t\nblocked words inside\n-----BEGIN SSH SIGNATURE-----\nAAAA\n-----END SSH SIGNATURE-----\n"
check("L5 a signed directive through stdin to the person ⇒ byte for byte", D, sent_body("--to", "person", "-", stdin=D.encode())[1])

print("chamber send: the signing app's own account counts like a person (k8scc#170)")
Room.presence.update({"@chamber-sign:fake": "online", "@signer-app:fake": "online"})
for lab, to in (("a", "chamber-sign"), ("b", "@chamber-sign:fake")):
    rc, b, e = sent_body("--to", to, Q)
    check("K1%s blocked to %s ⇒ the text, then one link" % (lab, to), (True, 1, True),
          (b.startswith(Q + "\n在 chamber-sign 開啟： chambersign://request?n="), len(LINK.findall(b)), "added the chamber-sign link" in e))
check("K2 ack to chamber-sign ⇒ byte for byte", "ack: on it", sent_body("--to", "chamber-sign", "ack: on it")[1])
check("K3 a text that already has a link, to chamber-sign ⇒ as it came", has, sent_body("--to", "chamber-sign", has)[1])
check("K4 control: blocked to another agent still gets none", Q, sent_body("--to", "fac", Q)[1])
OTHER = {"CHAMBER_SIGN_ACCOUNT": "signer-app"}
check("K5 CHAMBER_SIGN_ACCOUNT names another account ⇒ chamber-sign gets no link", Q, sent_body("--to", "chamber-sign", Q, env_extra=OTHER)[1])
check("K5b … and that account gets one", 1, len(LINK.findall(sent_body("--to", "signer-app", Q, env_extra=OTHER)[1])))
check("K5c … and a person still gets one", 1, len(LINK.findall(sent_body("--to", "person", Q, env_extra=OTHER)[1])))
check("K5d an empty CHAMBER_SIGN_ACCOUNT ⇒ chamber-sign as by default", 1,
      len(LINK.findall(sent_body("--to", "chamber-sign", Q, env_extra={"CHAMBER_SIGN_ACCOUNT": ""})[1])))
signers(None)
rc, b, e = sent_body("--to", "person", Q)
check("L6 no signer list ⇒ sent unchanged, and stderr says who is a person is not known", (Q, True), (b, "who is a person is not known" in e))
signers("# nobody\n")
check("L6b an empty list ⇒ the same", (Q, True), (lambda r: (r[1], "is empty" in r[2]))(sent_body("--to", "person", Q)))
check("K6 with no person known, chamber-sign still gets its link (it is known by name)", 1, len(LINK.findall(sent_body("--to", "chamber-sign", Q)[1])))
for k in ("@chamber-sign:fake", "@signer-app:fake"):
    Room.presence.pop(k)

check("R1 control: both names read", (0, "room-a\nroom-b"), client(ROOM_URL, "rooms")[:2])
Room.name_fault = 404
check("R2 a room the server says has no name goes by its id", (0, "!b:fake\nroom-a"), client(ROOM_URL, "rooms")[:2])
check("R2b and can be read by that id", 0, client(ROOM_URL, "read", "!b:fake")[0])
for fault, want in (("hangup", 2), (500, 1), ("bare404", 1), ("noname200", 2)):
    Room.name_fault = fault
    rc, o, e = client(ROOM_URL, "rooms")
    check("R3 the name request fails (%s) ⇒ %d, and no id stands in for a name" % (fault, want), (want, ""), (rc, o))
Room.name_fault = "hangup"
rc, o, e = client(ROOM_URL, "read", "room-a")
check("R4 with one name unread, reading another room is cannot-measure, not \"not in that room\"", (2, False), (rc, "not in a room named" in e))
Room.name_fault = None
check("R5 control: read again once the name answers", 0, client(ROOM_URL, "read", "room-a")[0])

print("chamber read: what you have already answered (k8scc#101)")
def m(eid, sender, to, body, ts, rel=None, irt=None, fallback=None):
    c = {"msgtype": "m.text", "body": body, "m.mentions": {"room": True} if to == "all" else {"user_ids": [to]}}
    if rel:
        c["m.relates_to"] = {"rel_type": "m.thread", "event_id": rel}
        if irt:
            c["m.relates_to"].update({"is_falling_back": bool(fallback), "m.in_reply_to": {"event_id": irt}})
    return {"type": "m.room.message", "event_id": eid, "sender": sender, "origin_server_ts": 1763700000000 + ts, "content": c}
R0, R1, R2, R3, R4 = "$req0zzzzzzzzz", "$req1aaaaaaaaa", "$req2bbbbbbbbb", "$req3ccccccccc", "$req4ddddddddd"
R5, X5, R6, X6 = "$req5mmmmmmmmm", "$fol5nnnnnnnnn", "$req6ooooooooo", "$fol6ppppppppp"
Room.chunk = list(reversed([
    m(R0, "@fac:fake", "@t:fake", "T0: answered the old way, no thread, no id", 500),
    m("$old0hhhhhhhhh", "@t:fake", "@fac:fake", "done", 600),
    m(R1, "@fac:fake", "@t:fake", "T1: delete the route", 1000),
    m("$ack1eeeeeeeee", "@t:fake", "@fac:fake", "ack", 2000, rel=R1),                      # a reply in the thread
    m("$mid1jjjjjjjjj", "@fac:fake", "@t:fake", "T1b: cancelled by a later request", 2500),  # between my messages, no mark
    m(R2, "@fac:fake", "@t:fake", "T2: may I change the bridge", 3000),
    m("$ask2fffffffff", "@t:fake", "@person:fake", "blocked: about %s, may I?" % R2, 4000),  # the question for a person names it
    m("$see2iiiiiiiii", "@t:fake", "@fac:fake", "see $ack1eeeeeeeee", 4500),                # my own message naming my own
    m(R3, "@fac:fake", "@t:fake", "T3: check the backups", 5000),
    m("$oth3ggggggggg", "@fac:fake", "@t:fake", "a reminder about T3", 6000, rel=R3),    # someone else's reply in its thread
    m(R4, "@fac:fake", "all", "T4: everyone, report", 7000),
]))
Room.chunk_full = list(Room.chunk)
rc, o, e = client(ROOM_URL, "read", "room-a")
line = lambda eid: next((l for l in o.splitlines() if " %s " % eid in l), "")
check("A1 a request with my reply in its thread is marked, naming the reply", (0, True), (rc, line(R1).endswith("(answered by you: $ack1eeeeeeeee)")))
check("A2 a request my question for a person names is marked too", True, line(R2).endswith("(answered by you: $ask2fffffffff)"))
check("A3 control: a request with only someone else's reply in its thread is not marked", (True, False),
      (bool(line(R3)), "answered" in line(R3)))
check("A4 control: a request to all that nobody answered is not marked", (True, False), (bool(line(R4)), "answered" in line(R4)))
rc, o, e = client(ROOM_URL, "read", "room-a", "--unanswered")
ids = [l.split()[2] for l in o.splitlines() if l[:2] == "20"]
check("A5 --unanswered: only what others asked and I have not answered, oldest first", (0, [R3, "$oth3ggggggggg", R4]), (rc, ids))
check("A5b … older messages with no mark (also one between my messages) are not listed; stderr counts them", (False, False, True),
      (R0 in ids, "$mid1jjjjjjjjj" in ids, "(2 older message(s) with no mark" in e))
rc, o, e = client(ROOM_URL, "read", "room-a", "20", "--everything")
check("A5c control: a plain read still shows it, unmarked; and my own messages carry no mark", (True, False, False),
      (" %s " % R0 in o, "answered" in line(R0), "answered" in next((l for l in o.splitlines() if " $ack1eeeeeeeee " in l), "x answered")))
Room.chunk = [e_ for e_ in Room.chunk if e_["sender"] != "@t:fake"]
rc, o, e = client(ROOM_URL, "read", "room-a", "--unanswered")
ids = [l.split()[2] for l in o.splitlines() if l[:2] == "20"]
check("A5d with no message of mine in the window, everything addressed to me is listed", (0, [R0, R1, "$mid1jjjjjjjjj", R2, R3, "$oth3ggggggggg", R4]), (rc, ids))
Room.chunk = Room.chunk_full
rc, o, e = client(ROOM_URL, "read", "room-a", "--unanswered", "--everything")
ids = [l.split()[2] for l in o.splitlines() if l[:2] == "20"]
check("A6 --unanswered --everything: my own messages are never listed (and the others are)", (0, False, False, True),
      (rc, "$ack1eeeeeeeee" in ids, "$ask2fffffffff" in ids, R4 in ids))
Room.chunk = list(reversed([
    m(R5, "@fac:fake", "@t:fake", "T5: a request that is a thread root", 8000),
    m(X5, "@person:fake", "@t:fake", "T5x: a follow-up inside T5's thread", 8500, rel=R5),
    m("$ans5kkkkkkkkk", "@t:fake", "@person:fake", "ack T5x", 9000, rel=R5, irt=X5),          # into the thread, replying to X5
    m(R6, "@fac:fake", "@t:fake", "T6: another root", 9500),
    m(X6, "@fac:fake", "@t:fake", "T6x: latest in T6's thread", 9600, rel=R6),
    m("$ans6lllllllll", "@t:fake", "@fac:fake", "ack T6", 9700, rel=R6, irt=X6, fallback=True),  # a stock client's thread reply
]))
rc, o, e = client(ROOM_URL, "read", "room-a")
check("A7 a reply into a thread that names its target marks the target, not the root (k8scc#160)", (0, True, False),
      (rc, line(X5).endswith("(answered by you: $ans5kkkkkkkkk)"), "answered" in line(R5)))
check("A8 control: a stock client's thread reply (fallback in-reply-to) still marks the root, as before", True,
      line(R6).endswith("(answered by you: $ans6lllllllll)"))
Room.chunk = []
room.shutdown()


def verify(*args, env=None, stdin=None):
    e = {"PATH": os.environ["PATH"], "HOME": T}
    e.update(env or {})
    r = subprocess.run([sys.executable, "-I", VERIFY, *args], input=stdin, capture_output=True, env=e, cwd=T, timeout=60)
    return r.returncode, r.stdout, r.stderr.decode()


print("directive-verify: the signer directory (tasks 2.3)")
if not shutil.which("ssh-keygen"):
    res.append(False)
    print("FAIL CANNOT MEASURE: no ssh-keygen on this machine; the signer-directory cells did not run")
else:
    D = os.path.join(VEC, "directive.txt")
    check("V1 CHAMBER_SIGNERS_DIR names the directory", 0, verify(D, env={"CHAMBER_SIGNERS_DIR": VEC})[0])
    check("V2 unset: the home default, which is absent here (control)", 2, verify(D)[0])
    empty = os.path.join(T, "emptydir")
    os.mkdir(empty)
    check("V3 a directory without a list: cannot measure", 2, verify(D, env={"CHAMBER_SIGNERS_DIR": empty})[0])
    check("V4 --signers wins over the variable", 0, verify("--signers", os.path.join(VEC, "allowed_signers"), D, env={"CHAMBER_SIGNERS_DIR": empty})[0])
    check("V5 an empty variable is the same as unset", 2, verify(D, env={"CHAMBER_SIGNERS_DIR": ""})[0])

print("directive-verify: transcript pointers switched off (tasks 2.3)")
SES, REC = "11111111-2222-3333-4444-555555555555", "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
TR = os.path.join(T, "tr")
os.makedirs(os.path.join(TR, "proj"))
open(os.path.join(TR, "proj", SES + ".jsonl"), "w").write(json.dumps({
    "uuid": REC, "type": "user", "origin": {"kind": "human"}, "promptSource": "typed",
    "timestamp": "2026-11-19T00:00:00Z", "message": {"role": "user", "content": "restart the test pod"}}) + "\n")
PTR = "transcript:%s/%s" % (SES, REC)
base = ("--transcripts", TR, "--ledger", os.path.join(T, "ledger"))
rc, o, e = verify(*base, PTR)
check("T1 the pointer passes when the switch is absent (positive control)", (0, b"restart the test pod"), (rc, o))
rc, o, e = verify(*base, PTR, env={"CHAMBER_TRANSCRIPTS": "off"})
check("T2 off: the same pointer is cannot-measure, no words", (2, b"", True), (rc, o, "not read on this host" in e))
rc, o, e = verify(*base, "-", env={"CHAMBER_TRANSCRIPTS": "off"}, stdin=("please do it\n%s\n" % PTR).encode())
check("T3 off: a pointer inside a message, the same", (2, b""), (rc, o))
check("T4 off is not case-sensitive", 2, verify(*base, PTR, env={"CHAMBER_TRANSCRIPTS": "OFF"})[0])
check("T5 another value does not switch it off (control)", 0, verify(*base, PTR, env={"CHAMBER_TRANSCRIPTS": "on"})[0])
rc, o, e = verify("--transcripts", os.path.join(T, "nowhere"), PTR, env={"CHAMBER_TRANSCRIPTS": "off"})
check("T6 off: it says it did not look, not that it found nothing", (2, True, False), (rc, "not read on this host" in e, "no transcript" in e))
rc, o, e = verify("--transcripts", os.path.join(T, "nowhere"), PTR)
check("T7 without the switch the same call says it found nothing (control)", (2, True), (rc, "no transcript" in e))
check("T8 --use with the switch off records nothing", (2, False), (verify(*base, "--use", PTR, env={"CHAMBER_TRANSCRIPTS": "off"})[0], os.path.exists(os.path.join(T, "ledger"))))

print("directive-verify: step lists (R22; the original catches up with the installed copy, tasks 2.4)")
# Ported from the operator side's steps-test.py. The directive header below is the format
# directive-sign composes; that tool is not in this repo and must not be in the image, so this
# is a second definition of the format. ST1 and ST10 are the controls that it is still the one
# the verifier accepts. The key is made here and thrown away with T.
if not shutil.which("ssh-keygen"):
    res.append(False)
    print("FAIL CANNOT MEASURE: no ssh-keygen on this machine; the step-list cells did not run")
else:
    import datetime, hashlib
    SK = os.path.join(T, "stepkey")
    rig = subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", SK], capture_output=True).returncode == 0
    if rig:
        open(os.path.join(T, "step-signers"), "w").write('vector-person namespaces="chamber-directive" ' + open(SK + ".pub").read())
    now = datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0)
    hour = datetime.timedelta(hours=1)
    z = lambda t: t.strftime("%Y-%m-%dT%H:%M:%SZ")
    count = [0]

    def signed(words):
        count[0] += 1
        body = ("chamber-directive v1\nid: step%d\nsigner: vector-person\nissued: %s\nexpires: %s\ndelegable: yes\nto: any\n---\n"
                % (count[0], z(now - hour), z(now + hour))).encode() + words
        f = os.path.join(T, "stepmsg")
        open(f, "wb").write(body)
        if os.path.exists(f + ".sig"):
            os.remove(f + ".sig")
        if subprocess.run(["ssh-keygen", "-Y", "sign", "-f", SK, "-n", "chamber-directive", f], capture_output=True).returncode:
            return None
        return body + open(f + ".sig", "rb").read()

    SL = os.path.join(T, "step-ledger")

    def sv(msg, *args):
        rc, _, err = verify("--signers", os.path.join(T, "step-signers"), "--ledger", SL, "--transcripts", TR, *args,
                            *([] if msg is None else ["-"]), stdin=msg or b"")
        return rc, err

    def ledger_lines():
        return len(open(SL).read().splitlines()) if os.path.isfile(SL) else 0

    d = signed("do these three:\nsteps:\n1. merge the first\n2. mint the second\n3. push the third\n".encode()) if rig else None
    if d is None:
        res.append(False)
        print("FAIL CANNOT MEASURE: the throwaway key could not be made or could not sign; the step-list cells did not run")
    else:
        rc, e = sv(d)
        check("ST1 three steps, read: pass, none used, no ledger", (0, True, 0), (rc, "used: none" in e, ledger_lines()))
        check("ST2 --use without --step: fail, nothing recorded", (1, 0), (sv(d, "--use")[0], ledger_lines()))
        rc, e = sv(d, "--use", "--step", "1")
        check("ST3 --use --step 1: pass, names the step, one line", (0, True, 1), (rc, "step 1/3: merge the first" in e, ledger_lines()))
        check("ST4 step 1 again (read): used", 1, sv(d, "--step", "1")[0])
        check("ST5 --use --step 2: pass (the R22 cell; one use per step, not per directive)", (0, 2), (sv(d, "--use", "--step", "2")[0], ledger_lines()))
        rc, e = sv(d)
        check("ST6 read again: pass, used 1, 2", (0, True), (rc, "used: 1, 2" in e))
        check("ST7 --step 4 (not on the list)", (1, 2), (sv(d, "--use", "--step", "4")[0], ledger_lines()))
        check("ST8a --step 0", 1, sv(d, "--step", "0")[0])
        check("ST8b --step x", 1, sv(d, "--step", "x")[0])
        o = signed(b"delete the scratch branch\n")
        check("ST9 no list, --step 1: fail, nothing recorded", (1, 2), (sv(o, "--use", "--step", "1")[0], ledger_lines()))
        check("ST10 no list, --use, then again (control: used once as a whole, as before)", (0, 1, 3), (sv(o, "--use")[0], sv(o, "--use")[0], ledger_lines()))
        check("ST11 a gap (1, 3)", 1, sv(signed(b"steps:\n1. a\n3. c\n"))[0])
        check("ST12 two lists", 1, sv(signed(b"steps:\n1. a\nand\nsteps:\n1. b\n"))[0])
        check("ST13 `steps:` with no `1.` after it", 1, sv(signed(b"steps:\nfirst do a\n"))[0])
        check("ST14 step 3's words edited after signing", 1, sv(d.replace(b"push the third", b"push the fourth"), "--step", "3")[0])
        check("ST15a a transcript pointer with --step: fail, nothing recorded", (1, 3), (sv(None, "--use", "--step", "1", PTR)[0], ledger_lines()))
        check("ST15b the same pointer without --step (control: pointers unchanged)", (0, 4), (sv(None, "--use", PTR)[0], ledger_lines()))
        w = signed(b"steps:\n1. a\n2. b\n")
        whole = "signed:" + hashlib.sha256(w.rsplit(b"-----BEGIN SSH SIGNATURE-----", 1)[0]).hexdigest()
        open(SL, "a").write(whole + "\t2026-01-01T00:00:00Z\n")
        check("ST16 a whole-directive use in the ledger blocks every step", 1, sv(w, "--step", "2")[0])
        check("ST17 numbered lines without `steps:` are not a list: --step fails", 1, sv(signed(b"1. a\n2. b\n"), "--step", "1")[0])
        x = signed(b"steps:\n1. a\n2. b\nthen prose\n3. c\n")
        rc, e = sv(x)
        check("ST18 the list ends at the first other line (2 steps, not 3)", (0, True, 1), (rc, "2 step(s)" in e, sv(x, "--step", "3")[0]))

print("directive-verify: the signed form (tasks 2.2; ported from the operator side's directive-test.py)")
# Same second definition of the header as the step-list cells above; D1 is its control. Keys are
# made here. Not ported: the fixed sk-ecdsa vector (test/chamber-controls.sh has it), the round
# trip through a real room (needs a server), and directive-sign's own refusal (not in this repo).
if not shutil.which("ssh-keygen"):
    res.append(False)
    print("FAIL CANNOT MEASURE: no ssh-keygen on this machine; the signed-form cells did not run")
else:
    KA, KB = os.path.join(T, "dka"), os.path.join(T, "dkb")
    rig = all(subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", k], capture_output=True).returncode == 0 for k in (KA, KB))
    DS = os.path.join(T, "dsig")
    os.mkdir(DS)
    if rig:
        open(os.path.join(DS, "allowed_signers"), "w").write('vector-person namespaces="chamber-directive" ' + open(KA + ".pub").read())
    WORDS = "把 test-cluster 重開一次 \n".encode()
    dn = [0]

    def header(to="any", signer="vector-person", issued=None, expires=None, delegable="yes"):
        dn[0] += 1
        return ("chamber-directive v1\nid: d%d\nsigner: %s\nissued: %s\nexpires: %s\ndelegable: %s\nto: %s\n---\n"
                % (dn[0], signer, z(issued or now - hour), z(expires or now + hour), delegable, to)).encode()

    def sig(body, key=KA, ns="chamber-directive"):
        f = os.path.join(T, "dmsg")
        open(f, "wb").write(body)
        if os.path.exists(f + ".sig"):
            os.remove(f + ".sig")
        if subprocess.run(["ssh-keygen", "-Y", "sign", "-f", key, "-n", ns, f], capture_output=True).returncode:
            raise RuntimeError("sign")
        return open(f + ".sig", "rb").read()

    def mk(words=WORDS, key=KA, ns="chamber-directive", **h):
        body = header(**h) + words
        return body, body + sig(body, key, ns)

    DL = os.path.join(T, "d-ledger")

    def dv(msg, *args, sdir=DS, ledger=DL, env=None):
        return verify("--signers", os.path.join(sdir, "allowed_signers"), "--ledger", ledger, "--transcripts", TR, *args,
                      *([] if msg is None else ["-"]), stdin=msg or b"", env=env)

    def dlines(p=DL):
        return len(open(p).read().splitlines()) if os.path.isfile(p) else None

    try:
        if not rig:
            raise RuntimeError("keygen")
        s, d = mk()
        check("D1 valid, to any (positive control)", 0, dv(d)[0])
        w = "line one \n---\n中文\n".encode()
        rc, o, _ = dv(mk(w)[1], "--print-body")
        check("D2 --print-body returns the words byte for byte", (0, w), (rc, o))
        s3, d3 = mk(to="im-a")
        check("D3a to: me", 0, dv(d3, "--me", "im-a")[0])
        check("D3b to: someone else", 1, dv(d3, "--me", "im-b")[0])
        check("D3c to: someone, and I do not know who I am", 2, dv(d3)[0])
        check("D3d to: me, by CHAMBER_ACCOUNT", (0, 1), (dv(d3, env={"CHAMBER_ACCOUNT": "im-a"})[0], dv(d3, env={"CHAMBER_ACCOUNT": "im-b"})[0]))
        check("D4 one word changed", 1, dv(d.replace(b"test-cluster", b"prod-cluster"))[0])
        check("D5 trailing space removed", 1, dv(d.replace("次 \n".encode(), "次\n".encode()))[0])
        check("D6 signed by a key that is not on the list", 1, dv(mk(key=KB)[1])[0])
        check("D7 right key, other purpose string", 1, dv(mk(ns="something-else")[1])[0])
        check("D8 expired", 1, dv(mk(issued=now - 3 * hour, expires=now - hour)[1])[0])
        s9, d9 = mk()
        check("D9 expiry edited after signing", 1, dv(d9.replace(("expires: %s" % z(now + hour)).encode(), b"expires: 2099-01-01T00:00:00Z"))[0])
        check("D9c control: that edit changed the text", True, b"2099-01-01" in d9.replace(("expires: %s" % z(now + hour)).encode(), b"expires: 2099-01-01T00:00:00Z"))
        check("D10 no signature block", 2, dv(s)[0])
        nol = os.path.join(T, "no-list")
        os.mkdir(nol)
        check("D11 no signer list", 2, dv(d, sdir=nol)[0])
        sn, dno = mk(delegable="no")
        check("D12a delegable no, direct", 0, dv(dno)[0])
        check("D12b delegable no, relayed", 1, dv(dno, "--relayed")[0])
        check("D12c delegable yes, relayed (positive control)", 0, dv(d, "--relayed")[0])
        check("D13 issued in the future", 1, dv(mk(issued=now + 2 * hour, expires=now + 3 * hour)[1])[0])
        check("D14 the header names a person the key is not listed for", 1, dv(mk(signer="mallory")[1])[0])
        fake = b"do X\n-----BEGIN SSH SIGNATURE-----\nAAAA\n-----END SSH SIGNATURE-----\nand also Y\n"
        rc, o, _ = dv(mk(fake)[1], "--print-body")
        check("D15 words that contain a look-alike signature block", (0, fake), (rc, o))
        check("D16 a header line removed (expires)", 1, dv(b"\n".join(l for l in d.split(b"\n") if not l.startswith(b"expires:")))[0])
        other = mk(b"other words\n")[1]
        check("D17 a second directive's signature under these words", 1,
              dv(s + b"-----BEGIN SSH SIGNATURE-----" + other.rsplit(b"-----BEGIN SSH SIGNATURE-----", 1)[1])[0])

        print("directive-verify: a revoked key (the list beside allowed_signers)")
        RV = os.path.join(T, "drev")
        os.mkdir(RV)
        open(os.path.join(RV, "allowed_signers"), "w").write(
            'vector-person namespaces="chamber-directive" ' + open(KA + ".pub").read()
            + 'vector-person namespaces="chamber-directive" ' + open(KB + ".pub").read())
        da, db = mk()[1], mk(key=KB)[1]
        check("R1 two keys listed, none revoked: both pass (control)", (0, 0), (dv(da, sdir=RV)[0], dv(db, sdir=RV)[0]))
        open(os.path.join(RV, "revoked_signers"), "w").write("# revoked\n" + " ".join(open(KA + ".pub").read().split()[:2]) + "\n")
        rc, _, e = dv(da, sdir=RV)
        check("R2 the revoked key: fail, and the reason says revoked", (1, True), (rc, "revoked" in e))
        check("R3 the other key of the same person still passes", 0, dv(db, sdir=RV)[0])
        open(os.path.join(RV, "revoked_signers"), "w").write("")
        check("R4 an empty revoked list revokes nothing (control)", 0, dv(da, sdir=RV)[0])

        print("directive-verify: used once (ported from once-test.py)")
        one = lambda **h: mk(b"delete the scratch branch\n", **h)[1]
        d = one()
        check("O1 verify twice without --use; no ledger appears", (0, 0, None), (dv(d)[0], dv(d)[0], dlines()))
        check("O2a --use the first time", (0, 1), (dv(d, "--use")[0], dlines()))
        rc, _, e = dv(d)
        check("O2b then without --use", (1, True), (rc, "already used" in e))
        check("O2c then with --use; the ledger still has one line", (1, 1), (dv(d, "--use")[0], dlines()))
        check("O3 another directive, same words (control)", (0, 2), (dv(one(), "--use")[0], dlines()))
        os.mkdir(os.path.join(T, "dirledger"))
        check("O4 the ledger path is a directory", 2, dv(one(), ledger=os.path.join(T, "dirledger"))[0])
        open(os.path.join(T, "afile"), "w").write("x")
        check("O5 --use, and the ledger cannot be created", 2, dv(one(), "--use", ledger=os.path.join(T, "afile", "ledger"))[0])
        d = one()
        check("O6a tampered, --use: fails and is not recorded", (1, 2), (dv(d.replace(b"scratch", b"main"), "--use")[0], dlines()))
        check("O6b expired, --use: not recorded", (1, 2), (dv(one(issued=now - 3 * hour, expires=now - hour), "--use")[0], dlines()))
        check("O6c relayed and delegable no, --use: not recorded", (1, 2), (dv(one(delegable="no"), "--relayed", "--use")[0], dlines()))
        REC2 = "bbbbbbbb-bbbb-cccc-dddd-eeeeeeeeeeee"
        open(os.path.join(TR, "proj", SES + ".jsonl"), "a").write(json.dumps({
            "uuid": REC2, "type": "user", "origin": {"kind": "peer"}, "timestamp": "2026-11-19T00:00:00Z",
            "message": {"role": "user", "content": "restart the test pod"}}) + "\n")
        rc, o, _ = dv(None, "--use", PTR)
        check("O7a a pointer, --use (positive control)", (0, b"restart the test pod", 3), (rc, o, dlines()))
        check("O7b the same pointer again", 1, dv(None, PTR)[0])
        check("O7c a peer's record, --use: fails and is not recorded", (1, 3), (dv(None, "--use", "transcript:%s/%s" % (SES, REC2))[0], dlines()))
    except RuntimeError as ex:
        res.append(False)
        print("FAIL CANNOT MEASURE: a throwaway key could not be made or could not sign (%s); the cells after this line did not run" % ex)

print("image defaults")
df = open(os.path.join(ROOT, "Dockerfile")).read()
check("I1 the image sets the signer directory", True, "ENV CHAMBER_SIGNERS_DIR=/etc/chamber/signers \\\n    CHAMBER_TRANSCRIPTS=off\n" in df)
check("I2 control: a value nobody set", False, "CHAMBER_TRANSCRIPTS=on\n" in df)

for s in (tcp, ux):
    s.shutdown()
shutil.rmtree(T, ignore_errors=True)
print("\nchamber tool controls: %d passed, %d failed" % (res.count(True), res.count(False)))
sys.exit(0 if all(res) else 1)
