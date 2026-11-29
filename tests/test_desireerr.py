import contextlib
import http.client
import json
import os
import sys
import tempfile
import threading
import unittest
import unittest.mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import desireerr as d  # noqa: E402

# Never read a real Whisparr's API key from a test.
d.WHISPARR_CONFIGS = [Path(tempfile.gettempdir()) / "desireerr-tests-no-whisparr" / "config.xml"]
os.environ.pop("DESIREERR_WHISPARR_CONFIG", None)


class FakeWhisparr(d.Whisparr):
    """Whisparr's API as a dict of (method, path) -> handler; records every call."""

    def __init__(self, db, routes):
        super().__init__(db)
        self.routes = routes
        self.calls = []

    def creds(self):
        return "http://whisparr", "KEY"

    def call(self, method, path, body=None, params=None, timeout=30):
        self.calls.append((method, path, body, params))
        handler = self.routes.get((method, path))
        if handler is None:
            raise d.ApiError(502, f"unexpected {method} {path}")
        return handler(body, params) if callable(handler) else handler


class FakeStash:
    def __init__(self, scenes):
        self.scenes = scenes
        self.listed = []         # what query_scenes answers: scene cards, newest change first
        self.queries = []

    def find_scene(self, sid):
        return self.scenes.get(sid)

    def find_scenes(self, ids):
        return [self.scenes[i] for i in ids if i in self.scenes]

    def names(self, kind, ids):
        return {i: f"Name {i[:4]}" for i in ids}

    def query_scenes(self, inp, ttl=300):
        self.queries.append(dict(inp))
        start = (inp["page"] - 1) * inp["per_page"]
        return {"count": len(self.listed), "scenes": self.listed[start:start + inp["per_page"]]}

    tags = {}                 # scene id -> its tag ids (for the checks StashDB can't take)

    def find_many(self, field, ids, selection, fragments="", ttl=300):
        return [{"id": i, "tags": [{"id": t} for t in self.tags.get(i, [])]} for i in ids]

    def find_tag(self, tid):
        return {"id": tid, "name": f"Tag {tid[-1]}"} if tid.startswith("aaaaaaaa") else None

    kinds = {}                # tag id -> the kind of scene it tells (see StashDB.kind_tags)

    def kind_tags(self):
        return self.kinds

    favourites = []           # StashDB's favourite performers

    def query_performers(self, inp):
        return {"count": len(self.favourites), "performers": [{"id": i} for i in self.favourites]}


SCENE = "11111111-2222-3333-4444-555555555555"
OTHER = "99999999-8888-7777-6666-555555555555"


def scene(sid=SCENE):
    return {"id": sid, "title": "A scene", "release_date": "2026-11-01",
            "studio": {"id": "s1", "name": "Studio"},
            "images": [{"url": "https://cdn.stashdb.org/a", "width": 1280, "height": 720},
                       {"url": "https://cdn.stashdb.org/b", "width": 600, "height": 900}]}


OPEN = []  # the apps' databases, closed when the tests are done


def tearDownModule():
    while OPEN:
        OPEN.pop().conn.close()


def make_app(tmp, routes=None):
    app = d.App(Path(tmp) / "data", Path(tmp) / "cache")
    OPEN.append(app.db)
    app.whisparr = FakeWhisparr(app.db, routes or {})
    app.whisparr.index_time = app.whisparr.queue_time = 9e18  # never refresh on its own
    app.stash = FakeStash({SCENE: scene(), OTHER: scene(OTHER)})
    app.notify.background = False
    app.background_scales = False   # tests measure when they want to (measure_scale)
    app.pushes = []
    app.notify.post = lambda server, body: app.pushes.append((server, body)) or True
    return app


class Passwords(unittest.TestCase):
    def test_round_trip(self):
        salt, digest = d.hash_password("correct horse")
        self.assertTrue(d.check_password("correct horse", salt, digest))
        self.assertFalse(d.check_password("wrong horse", salt, digest))

    def test_salted(self):
        self.assertNotEqual(d.hash_password("same")[1], d.hash_password("same")[1])


class SceneQuery(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.app = make_app(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_defaults(self):
        inp = self.app.scene_input({})
        self.assertEqual(inp, {"page": 1, "per_page": 40, "sort": "DATE", "direction": "DESC"})

    def test_tags_all_and_any(self):
        inp = self.app.scene_input({"tags": f"{SCENE},{OTHER}"})
        self.assertEqual(inp["tags"], {"value": [SCENE, OTHER], "modifier": "INCLUDES_ALL"})
        inp = self.app.scene_input({"tags": SCENE, "tag_mode": "any"})
        self.assertEqual(inp["tags"]["modifier"], "INCLUDES")

    def test_excluded_tags_alone_go_to_stashdb(self):
        inp = self.app.scene_input({"not_tags": SCENE})
        self.assertEqual(inp["tags"], {"value": [SCENE], "modifier": "EXCLUDES"})

    def test_included_tags_win_the_one_criterion(self):
        inp = self.app.scene_input({"tags": SCENE, "not_tags": OTHER})
        self.assertEqual(inp["tags"], {"value": [SCENE], "modifier": "INCLUDES_ALL"})

    def test_bad_ids_and_values_are_dropped(self):
        inp = self.app.scene_input({"tags": "x\" } evil,", "sort": "DROP", "per_page": "9999",
                                    "after": "yesterday", "favorites": "NOPE"})
        self.assertNotIn("tags", inp)
        self.assertEqual(inp["sort"], "DATE")
        self.assertEqual(inp["per_page"], d.PER_PAGE_MAX)
        self.assertNotIn("date", inp)
        self.assertNotIn("favorites", inp)

    def test_one_studio_with_sub_studios(self):
        self.assertEqual(self.app.scene_input({"studios": SCENE, "sub_studios": "1"})["parentStudio"], SCENE)
        self.assertEqual(self.app.scene_input({"studios": SCENE})["studios"],
                         {"value": [SCENE], "modifier": "INCLUDES"})

    def test_dates(self):
        self.assertEqual(self.app.scene_input({"after": "2026-01-01"})["date"],
                         {"value": "2026-01-01", "modifier": "GREATER_THAN"})

    def test_find_many_ignores_odd_ids(self):
        stash = d.StashDB(lambda: "KEY")
        seen = []
        stash.query = lambda q, v=None, ttl=300, key=None: seen.append(q) or {"a0": {"id": SCENE, "name": "x"}}
        self.assertEqual(stash.names("tags", [SCENE, '") { evil }']), {SCENE: "x"})
        self.assertEqual(seen[0].count("findTag("), 1)


class States(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.app = make_app(self.tmp.name)
        self.w = self.app.whisparr

    def tearDown(self):
        self.tmp.cleanup()

    def entry(self, **kw):
        base = {"id": 7, "monitored": False, "has_file": False, "file_added": "", "item_type": "scene"}
        base.update(kw)
        self.w.index[SCENE] = base

    def test_not_in_whisparr(self):
        self.assertEqual(self.app.state(SCENE)["status"], "none")

    def test_unmonitored_is_not_requested(self):
        self.entry()
        self.assertEqual(self.app.state(SCENE)["status"], "none")

    def test_order(self):
        self.entry(monitored=True)
        self.assertEqual(self.app.state(SCENE)["status"], "processing")
        self.w.queue[7] = {"progress": 40, "status": "downloading", "timeleft": "00:10:00"}
        st = self.app.state(SCENE)
        self.assertEqual((st["status"], st["progress"]), ("downloading", 40))
        self.entry(monitored=True, has_file=True)
        self.assertEqual(self.app.state(SCENE)["status"], "available")

    def test_own_requests(self):
        self.assertEqual(self.app.state(SCENE, {"id": 1, "status": "pending"})["status"], "pending")
        self.assertEqual(self.app.state(SCENE, {"id": 1, "status": "declined"})["status"], "declined")


class Requests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.added = []
        routes = {
            ("GET", "movie"): [],
            ("GET", "lookup/scene"): lambda b, p: [{"foreignId": p["term"][6:], "movie": {
                "title": "A scene", "foreignId": p["term"][6:], "itemType": "scene", "id": 0}}],
            ("POST", "movie"): lambda b, p: self.added.append(b) or {"id": 42},
            ("GET", "qualityprofile"): [{"id": 1, "name": "Any"}, {"id": 4, "name": "HD"}],
            ("GET", "rootfolder"): [{"path": "/x/HD"}, {"path": "/x/SD"}],
            ("GET", "studio"): [{"qualityProfileId": 4}, {"qualityProfileId": 4}, {"qualityProfileId": 1}],
        }
        self.app = make_app(self.tmp.name, routes)
        self.admin = self.app.db.one("SELECT * FROM users WHERE id = ?",
                                     (self.app.create_user("boss", "password1", is_admin=True),))
        self.user = self.app.db.one("SELECT * FROM users WHERE id = ?",
                                    (self.app.create_user("guest", "password1"),))

    def tearDown(self):
        self.tmp.cleanup()

    def test_user_request_waits_for_approval(self):
        r = self.app.request_scene(self.user, SCENE)
        self.assertEqual((r["status"], r["state"]["status"]), ("pending", "pending"))
        self.assertEqual(self.added, [])
        with self.assertRaises(d.ApiError):
            self.app.request_scene(self.user, SCENE)

    def test_admin_request_adds_and_searches(self):
        r = self.app.request_scene(self.admin, SCENE)
        self.assertEqual((r["status"], r["whisparr_id"], r["state"]["status"]), ("approved", 42, "processing"))
        movie = self.added[0]
        self.assertNotIn("id", movie)
        self.assertEqual((movie["qualityProfileId"], movie["rootFolderPath"], movie["monitored"]), (4, "/x/HD", True))
        self.assertEqual(movie["addOptions"]["searchForMovie"], True)

    def test_existing_unmonitored_scene_is_monitored_and_searched(self):
        put = []
        self.app.whisparr.routes.update({
            ("GET", "movie"): [{"id": 5, "stashId": SCENE}],
            ("GET", "movie/5"): {"id": 5, "stashId": SCENE, "monitored": False, "hasFile": False},
            ("PUT", "movie/5"): lambda b, p: put.append(b) or b,
            ("POST", "command"): lambda b, p: put.append(b) or {},
        })
        self.app.request_scene(self.admin, SCENE)
        self.assertTrue(put[0]["monitored"])
        self.assertEqual(put[1], {"name": "MoviesSearch", "movieIds": [5]})

    def test_failed_send_is_kept_with_its_reason(self):
        self.app.whisparr.routes[("GET", "lookup/scene")] = []
        with self.assertRaises(d.ApiError):
            self.app.request_scene(self.admin, SCENE)
        row = self.app.db.one("SELECT * FROM requests")
        self.assertEqual(row["status"], "failed")
        self.assertIn("couldn't find", row["error"])

    def test_approve_and_decline(self):
        r = self.app.request_scene(self.user, SCENE)
        self.assertEqual(self.app.approve(self.admin, r["id"])["status"], "approved")
        r2 = self.app.request_scene(self.user, OTHER)
        self.assertEqual(self.app.decline(self.admin, r2["id"])["status"], "declined")

    def test_users_see_only_their_requests(self):
        self.app.request_scene(self.user, SCENE)
        self.app.request_scene(self.admin, OTHER)
        self.assertEqual(self.app.list_requests(self.user, "all", 1)["count"], 1)
        self.assertEqual(self.app.list_requests(self.admin, "all", 1)["count"], 2)


class Follow(unittest.TestCase):
    """Following: a saved search for the new scenes, requested in Desireerr; Whisparr follows
    nothing."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.put = []
        self.app = make_app(self.tmp.name, {
            ("GET", "performer"): [{"id": 3, "foreignId": OTHER, "name": "Old Follow", "monitored": True,
                                    "afterDate": "2026-10-30T00:00:00Z"},
                                   {"id": 4, "foreignId": SCENE, "name": "Catalogue", "monitored": False}],
            ("GET", "studio"): [],
            ("PUT", "performer/3"): lambda b, p: self.put.append(b) or b,
        })
        self.app.stash.query_performers = lambda inp: {"count": 0, "performers": []}  # no StashDB favourites
        self.admin = self.user("boss", True)
        self.guest = self.user("guest", False)

    def tearDown(self):
        self.tmp.cleanup()

    def user(self, name, admin):
        self.app.create_user(name, "password1", is_admin=admin)
        return self.app.db.one("SELECT * FROM users WHERE username = ?", (name,))

    def test_a_follow_is_a_saved_search_for_new_scenes(self):
        app = self.app
        self.assertEqual(app.set_follow(self.guest, "performer", SCENE, True), {"followed": True, "since": d.today()})
        app.set_follow(self.guest, "performer", SCENE, True)  # twice: still one
        w = app.db.all("SELECT * FROM watches")
        self.assertEqual([(x["name"], x["query"], x["since"], x["follow"], x["user_id"]) for x in w],
                         [("Following Name 1111", f"performers={SCENE}", d.today(), f"performer:{SCENE}", self.guest["id"])])
        self.assertEqual(app.whisparr.calls, [])                                  # Whisparr isn't told
        self.assertFalse(app.follow_state(self.admin, "performer", SCENE)["followed"])  # the guest's
        self.assertEqual([f["id"] for f in app.follows(self.guest, "performer")], [SCENE])
        self.assertEqual(app.favourite_performers(self.guest), {SCENE})
        self.assertEqual(app.favourite_performers(self.admin), set())

    def test_unfollow_keeps_the_requests(self):
        app = self.app
        app.set_follow(self.guest, "studio", SCENE, True)
        wid = app.db.one("SELECT id FROM watches")["id"]
        app.db.run("INSERT INTO requests(scene_id, title, user_id, status, created, via, watch_id) "
                   "VALUES (?, 't', ?, 'pending', 0, 'Following Name 1111', ?)", (OTHER, self.guest["id"], wid))
        self.assertEqual(app.set_follow(self.guest, "studio", SCENE, False), {"followed": False, "since": None})
        self.assertEqual(app.db.all("SELECT * FROM watches"), [])
        self.assertEqual(len(app.db.all("SELECT * FROM requests")), 1)

    def test_other_filters_make_it_a_plain_saved_search(self):
        app = self.app
        app.set_follow(self.guest, "performer", SCENE, True)
        wid = app.db.one("SELECT id FROM watches")["id"]
        app.save_watch(self.guest, {"query": f"performers={SCENE}&tags={TAG}"}, wid)
        self.assertFalse(app.follow_state(self.guest, "performer", SCENE)["followed"])

    def test_whisparr_follows_are_taken_over(self):
        self.assertEqual(self.app.adopt_whisparr_follows(), ["performer Old Follow"])
        w = self.app.db.one("SELECT * FROM watches")
        self.assertEqual((w["user_id"], w["since"], w["follow"]), (self.admin["id"], "2026-10-30", f"performer:{OTHER}"))
        self.assertEqual((self.put[0]["id"], self.put[0]["monitored"]), (3, False))

    def test_nothing_taken_over_without_an_admin(self):
        self.app.db.run("DELETE FROM users WHERE is_admin = 1")
        self.assertEqual(self.app.adopt_whisparr_follows(), [])
        self.assertEqual(self.put, [])


class Init(unittest.TestCase):
    """desireerr.py init: the admin from a shared login, the StashDB key from Whisparr."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.data = Path(self.tmp.name) / "data"

    def tearDown(self):
        self.tmp.cleanup()

    def app(self, setup_code=False):
        app = d.App(self.data, None, setup_code=setup_code)
        OPEN.append(app.db)
        return app

    def run_init(self, user="alice", password="pw", key=""):
        app = self.app()
        return app, d.init(app, user, password, key)

    def users(self, app):
        return [(u["username"], u["is_admin"]) for u in app.users()]

    def test_creates_the_admin_once(self):
        app, done = self.run_init(key="KEY1")
        self.assertEqual(done, ["created the admin 'alice'", "StashDB key: set"])
        self.assertEqual(self.users(app), [("alice", 1)])
        self.assertEqual(app.db.setting("stashdb_key"), "KEY1")
        app, done = self.run_init(key="KEY1")
        self.assertEqual(done, ["admin 'alice': up to date", "StashDB key: up to date"])
        self.assertEqual(self.users(app), [("alice", 1)])

    def test_short_shared_passwords_are_fine(self):
        app, _ = self.run_init(password="abc")
        user = app.db.one("SELECT * FROM users")
        self.assertTrue(d.check_password("abc", user["pw_salt"], user["pw_hash"]))

    def test_admin_follows_a_changed_login(self):
        self.run_init()
        app, done = self.run_init(password="new")
        self.assertEqual(done[0], "admin login updated (user 'alice')")
        app, done = self.run_init(user="bob", password="new2")
        self.assertEqual(self.users(app), [("bob", 1)])
        user = app.db.one("SELECT * FROM users")
        self.assertTrue(d.check_password("new2", user["pw_salt"], user["pw_hash"]))

    def test_an_admin_made_by_hand_is_left_alone(self):
        app = self.app()
        app.create_user("carol", "handmade1", is_admin=True)
        app, done = self.run_init()
        self.assertEqual(done[0], "has its own admin, made on its first visit; not changing it")
        self.assertEqual(self.users(app), [("carol", 1)])

    def test_same_login_made_by_hand_is_adopted(self):
        app = self.app()
        app.create_user("alice", "pw-by-hand", is_admin=True)
        _, done = self.run_init(password="pw-by-hand")
        self.assertEqual(done[0], "admin 'alice': up to date")
        _, done = self.run_init(password="changed")
        self.assertEqual(done[0], "admin login updated (user 'alice')")

    def test_a_key_set_in_settings_wins(self):
        app, _ = self.run_init(key="FROM-WHISPARR")
        app.db.set_settings({"stashdb_key": "MINE"})
        app, done = self.run_init(key="FROM-WHISPARR")
        self.assertEqual(done[1], "StashDB key: keeps the one set in Desireerr")
        self.assertEqual(app.db.setting("stashdb_key"), "MINE")

    def test_removes_the_setup_code(self):
        app = self.app(setup_code=True)
        self.assertTrue((self.data / "setup-code").exists())
        self.run_init()
        self.assertFalse((self.data / "setup-code").exists())

    def test_command_reads_the_environment(self):
        env = {"DESIREERR_ADMIN_USER": "alice", "DESIREERR_ADMIN_PASSWORD": "pw",
               "DESIREERR_STASHDB_KEY": ""}
        with unittest.mock.patch.dict(d.os.environ, env):
            with unittest.mock.patch("sys.stdout") as out:
                self.assertEqual(d.cmd_init(["--data", str(self.data)]), 0)
        printed = "".join(c.args[0] for c in out.write.call_args_list)
        self.assertIn("created the admin 'alice'", printed)
        self.assertIn("no StashDB key yet", printed)


class Favourites(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.favs, self.posted = [], []
        self.app = make_app(self.tmp.name, {
            ("GET", "performer"): lambda b, p: [],
            ("GET", "lookup/performer"): [{"foreignId": SCENE, "performer": {"foreignId": SCENE, "name": "P"}}],
            ("POST", "performer"): lambda b, p: self.posted.append(b) or b,
            ("GET", "qualityprofile"): [{"id": 1, "name": "Any"}],
            ("GET", "rootfolder"): [{"path": "/x/HD"}],
            ("GET", "studio"): [],
        })
        self.app.whisparr.refresh_followed = lambda: None
        self.app.stash.set_favorite = lambda kind, sid, fav: self.favs.append((kind, sid, fav))

    def tearDown(self):
        self.tmp.cleanup()

    def test_favourites_only_touch_stashdb(self):
        self.assertEqual(self.app.set_favorite("performer", SCENE, True), {"is_favorite": True})
        self.app.set_favorite("studio", SCENE, False)
        self.assertEqual(self.favs, [("performer", SCENE, True), ("studio", SCENE, False)])
        self.assertEqual(self.app.whisparr.calls, [])     # nothing followed, nothing wanted


class Similar(unittest.TestCase):
    """The reels under a scene: with favourite performers, Discover, Together again."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.app = make_app(self.tmp.name)
        stash = self.app.stash
        sc = scene()
        sc["performers"] = [{"as": None, "performer": {"id": p}} for p in ("w1", "w2", "m1")]
        sc["tags"] = [{"id": "A", "category": {"group": "ACTION"}},
                      {"id": "B", "category": {"group": "SCENE"}},
                      {"id": "C", "category": {"group": "PEOPLE"}}]
        stash.scenes[SCENE] = sc
        stash.tags = {}
        self.listed, self.pairs, self.queries = [], {}, []  # StashDB's answer to every search
        self.favs = ["w1"]                                                  # liked performers
        self.app.performer_feelings = lambda user, named=False: {p: 1 for p in self.favs} if user else {}
        self.followed = ["f2", "f3"]                                         # the user follows
        self.app.follows = lambda user, kind=None: [
            {"kind": "performer", "id": i, "name": i, "since": "2026-11-01", "watch_id": 0}
            for i in self.followed] if user else []
        self.feel = {"A": 1, "D": 1, "E": -1}  # liked A and D, disliked E
        self.app.feelings = lambda user: self.feel if user else {}

        def query_scenes(inp, ttl=300):
            self.queries.append(inp)
            if inp.get("fail"):
                raise d.ApiError(502, "StashDB is down")
            return {"count": 0, "scenes": self.listed}
        stash.query_scenes = query_scenes
        stash.query_performers = lambda inp: {"count": len(self.favs),
                                              "performers": [{"id": i} for i in self.favs]}
        stash.query_scenes_many = lambda inputs, ttl=300: [
            self.pairs.get(tuple(i["performers"]["value"]), []) for i in inputs]

    def tearDown(self):
        self.tmp.cleanup()

    def card(self, sid, *people, date=""):
        return {"id": sid, "title": sid, "release_date": date,
                "performers": [{"as": None, "performer": {"id": p}} for p in people]}

    def rows(self, user={"id": 1}):
        return {r["key"]: [sc["id"] for sc in r["scenes"]] for r in self.app.similar(SCENE, user)["rows"]}

    def asked(self, people=None, tags=None):
        return any((q.get("performers") or {}).get("value") == people and (q.get("tags") or {}).get("value") == tags
                   for q in self.queries)

    def test_with_favourite_performers(self):
        self.listed = [self.card("x1", "w1"), self.card("x2", "w1", "f2"), self.card("x3", "f2"),
                       self.card(SCENE, "w1"), self.card("x4", "w2"), self.card("x5", "f2", "f3")]
        self.app.stash.tags = {"x1": ["A"], "x3": ["B", "C", "D"]}
        # x2: w1 here 25 + f2 10; x1: 25 + A (a favourite tag this scene has) 5; x5: 10 + 10;
        # x3: 10 + 1 + 1 + 2. x4 has no favourite: it's Discover's.
        rows = self.rows()
        self.assertEqual(rows["inner"], ["x2", "x1", "x5", "x3"])
        self.assertEqual(rows["discover"], ["x4"])
        self.assertTrue(self.asked(["f2", "f3", "w1"], ["A", "B"]))  # C is about looks
        self.assertTrue(self.asked(["w1"], ["A", "B"]))              # the favourite who's here
        self.assertTrue(self.asked(["f2", "f3", "w1"]))              # too few: any of theirs

    def test_discover_leaves_favourites_out(self):
        self.listed = [self.card("y1", "w1"), self.card("y2", "w2"), self.card("y3"), self.card("y4"),
                       self.card("y5", "f2"), self.card("y6", "m1", "w2")]
        self.app.stash.tags = {"y1": ["A"], "y2": ["B"], "y3": ["A"], "y4": ["D"]}
        # y6: two of the cast 10 (Together again would take it, if StashDB said so); y2: w2 5 +
        # B 1; y3: A 5; y4: D 2
        self.assertEqual(self.rows()["discover"], ["y6", "y2", "y3", "y4"])
        self.assertTrue(self.asked(["m1", "w2"], ["A", "B"]))
        self.assertTrue(self.asked(None, ["A"]))  # fewer tags, the favourite first

    def test_favourite_tags_count_only_for_the_user(self):
        self.listed = [self.card("y2", "w2"), self.card("y3"), self.card("y4")]
        self.app.stash.tags = {"y2": ["B", "C"], "y3": ["A"], "y4": ["D"]}
        self.assertEqual(self.rows(None)["discover"], ["y2", "y3", "y4"])  # 7, 1, 0

    def test_rare_tags_weigh_more(self):
        self.listed = [self.card("y1"), self.card("y2"), self.card("y3")]
        self.app.stash.tags = {"y1": ["A"], "y2": ["D"], "y3": ["B"]}
        self.app.rare = {"A": 0.25, "D": 3.0, "B": 2.0, "E": 0.25}
        # y2: D liked, rare: 2 * 3; y1: A liked and here too, but on every other scene: 5 / 4;
        # y3: B neutral, here too: 1 * 2
        self.assertEqual(self.rows()["discover"], ["y2", "y3", "y1"])
        self.assertTrue(self.asked(None, ["A", "B"]))  # the liked one first: rarity comes next
        self.feel = {"D": 1, "E": -1}
        self.app.stash.tags = {"y1": ["D", "E"], "y2": ["E"], "y3": ["B"]}
        # a common disliked tag takes off as much: y1 6 - 5
        self.assertEqual(self.rows()["discover"], ["y3", "y1"])
        self.assertTrue(self.asked(None, ["B", "A"]))  # among the neutral ones, the rarest first

    def test_performer_feelings(self):
        self.app.performer_feelings = lambda user, named=False: {"w1": -2, "d1": -1, "l1": 2} if user else {}
        self.listed = [self.card("x1", "w1"), self.card("x2", "f2"), self.card("x3", "f2", "d1"),
                       self.card("x4", "l1"), self.card("y1", "w2"), self.card("y2", "w2", "d1"),
                       self.card("y3", "w2", "w1")]
        rows = self.rows()
        # w1 hated (a favourite, here too): never; l1 loved: a favourite now; d1 disliked: -4
        self.assertEqual(rows["inner"], ["x2", "x4", "x3"])   # 10, 10, 10 - 4
        self.assertEqual(rows["discover"], ["y1", "y2"])      # 5, 5 - 4

    def test_rank_points(self):
        self.listed = [self.card("x1", "w1"), self.card("y1", "w2"), self.card("y2")]
        self.app.stash.tags = {"x1": ["A"], "y1": ["D"]}
        self.app.rare = {"D": 1.6}
        rows = {r["key"]: r["scenes"] for r in self.app.similar(SCENE, {"id": 1})["rows"]}
        self.assertEqual([sc["points"] for sc in rows["inner"]], [30])         # 25 + 5
        self.assertEqual([sc["points"] for sc in rows["discover"]], [8, 0])    # 5 + 3.2: rounded
        self.assertNotIn("points", self.listed[0])  # StashDB's cached card stays as it was

    def test_disliked_tags(self):
        self.listed = [self.card("x1", "w1"), self.card("x2", "w1"),
                       self.card("y1"), self.card("y2"), self.card("y3"), self.card("y4")]
        self.app.stash.tags = {"x1": ["E"], "x2": ["A"], "y1": ["E"], "y2": ["E", "A"],
                               "y3": ["E", "A", "D"], "y4": ["B"]}
        rows = self.rows()
        self.assertEqual(rows["inner"], ["x2"])            # never with the favourites
        self.assertEqual(rows["discover"], ["y3", "y4"])  # y3: 5 + 2 > 5, so 2; y2: 5, not more
        # nobody's: no feelings, no favourites (w1, here too: 5 each)
        self.assertEqual(self.rows(None)["discover"], ["x2", "x1", "y2", "y3", "y4", "y1"])

    def test_disliked_tags_are_not_searched_for(self):
        self.feel = {"A": 1, "D": 1, "B": -1, "C": -2}
        self.rows()
        self.assertTrue(self.asked(None, ["A"]))
        self.assertFalse(any("B" in (q.get("tags") or {}).get("value", []) for q in self.queries))

    def test_loved_and_hated_tags(self):
        self.feel = {"A": 2, "D": 2, "E": -1, "H": -2}
        self.listed = [self.card("x1", "w1"), self.card("x2", "w1"), self.card("y1"), self.card("y2"),
                       self.card("y3"), self.card("y4")]
        self.app.stash.tags = {"x1": ["A", "H"], "x2": ["D"], "y1": ["E", "D"], "y2": ["E", "A"],
                               "y3": ["H", "A", "D"], "y4": ["B"]}
        rows = self.rows()
        self.assertEqual(rows["inner"], ["x2"])            # x1 has a hated tag
        self.assertEqual(rows["discover"], ["y2", "y4"])  # y2: 10 > 5, so 5; y1: 4, not more than 5

    def test_discover_new_with_loved_tags_best_first(self):
        self.feel = {"A": 2, "D": 1, "E": -1, "H": -2}
        self.app.fav_tag_ids = lambda user: ["A", "D"]
        self.listed = [self.card(n) for n in ("n1", "n2", "n3", "n4", "n5", "n6", "n7")]  # newest first
        self.app.stash.tags = {"n1": ["D"], "n2": ["A"], "n3": ["A", "E"], "n4": ["A", "D"],
                               "n5": ["H", "A"], "n6": ["D"], "n7": ["A", "D", "E"]}
        got = [sc["id"] for sc in self.app.new_with_loved_tags({"id": 1})]
        self.assertEqual(got, ["n4", "n2", "n1", "n6", "n7"])  # 6, 4, 2, 2, 1; n3 4 < 5; n5 hated
        self.assertEqual((self.queries[-1]["tags"], self.queries[-1]["sort"], self.queries[-1]["per_page"]),
                         ({"value": ["A", "D"], "modifier": "INCLUDES"}, "DATE", d.DISCOVER_POOL))
        self.app.fav_tag_ids = lambda user: []
        self.assertEqual(self.app.new_with_loved_tags({"id": 1}), [])

    def test_discover_new_with_favourite_performers(self):
        self.feel = {"A": 1, "E": -1, "H": -2}
        self.listed = [self.card("z1", "w1"), self.card("z2", "f2"), self.card("z3", "f3"), self.card("z4", "w1")]
        self.app.stash.tags = {"z1": ["E", "A"], "z2": ["H"], "z4": ["A"]}
        self.assertEqual([sc["id"] for sc in self.app.new_with_favourites({"id": 1})], ["z3", "z4"])
        self.assertEqual(self.queries[-1]["performers"], {"value": ["f2", "f3", "w1"], "modifier": "INCLUDES"})
        self.favs, self.followed = [], []
        self.assertEqual(self.app.new_with_favourites({"id": 1}), [])

    def test_discover_is_kept_for_an_hour(self):
        user = {"id": 1}
        self.app.fav_tag_ids = lambda u: ["A"]
        self.listed = [self.card("n1", "w1")]
        first = self.app.discover(user)
        asked = len(self.queries)
        self.assertTrue(asked)
        again = self.app.discover(user)
        self.assertEqual(len(self.queries), asked)                         # StashDB not asked
        self.assertEqual(again["rows"], first["rows"])
        self.assertEqual(again["updated"], first["updated"])
        self.assertEqual([r["key"] for r in again["rows"]], ["trending", "favorites", "favtags", "performers", "added", "new", "popular"])
        self.app.discover({"id": 2})                                       # per user
        self.assertGreater(len(self.queries), asked)
        asked = len(self.queries)
        self.app.forget_discover(user)
        self.app.discover(user)
        self.assertGreater(len(self.queries), asked)
        asked = len(self.queries)
        with unittest.mock.patch.object(d, "DISCOVER_TTL", -1):         # an hour later
            self.app.discover(user)
        self.assertGreater(len(self.queries), asked)

    def test_discover_says_which_favourites_rows_are_unset(self):
        self.listed = []
        self.app.fav_tag_ids = lambda u: ["A"]
        rows = {r["key"]: r for r in self.app.discover({"id": 1})["rows"]}
        self.assertFalse(rows["favorites"].get("unset") or rows["favtags"].get("unset"))  # just empty
        self.favs, self.followed = [], []
        self.app.fav_tag_ids = lambda u: []
        rows = {r["key"]: r for r in self.app.discover({"id": 1})["rows"]}
        self.assertTrue(rows["favorites"]["unset"] and rows["favtags"]["unset"])
        self.assertFalse(rows["trending"].get("unset"))

    def test_discover_reload_asks_stashdb_anew(self):
        ttls = []
        queries = self.app.stash.query_scenes
        self.app.stash.query_scenes = lambda inp, ttl=300: ttls.append(ttl) or queries(inp, ttl)
        self.app.discover({"id": 1})
        self.app.discover({"id": 1}, fresh=True)
        self.assertTrue(ttls and ttls[0] and set(ttls[len(ttls) // 2:]) == {0})

    def test_discover_keeps_no_errors(self):
        queries = self.app.stash.query_scenes
        fail = [True]
        self.app.stash.query_scenes = lambda inp, ttl=300: queries(dict(inp, fail=fail[0] and inp["sort"] == "TRENDING"), ttl)
        self.assertIn("error", self.app.discover({"id": 1})["rows"][0])
        fail[0] = False
        self.assertNotIn("error", self.app.discover({"id": 1})["rows"][0])  # asked again

    def test_together_again_most_of_the_cast_then_newest(self):
        self.pairs = {("w1", "w2"): [self.card("t1", "w1", "w2", date="2020-01-01"),
                                      self.card(SCENE, "w1", "w2")],
                      ("w1", "m1"): [self.card("t2", "w1", "w2", "m1", date="2018-01-01"),
                                     self.card("t3", "w1", "m1", date="2022-01-01")],
                      ("w2", "m1"): [self.card("t2", "w1", "w2", "m1", date="2018-01-01")]}
        self.listed = [self.card("t1", "w1", "w2"), self.card("x1", "w1")]
        rows = self.rows()
        self.assertEqual(rows["together"], ["t2", "t3", "t1"])
        self.assertEqual(rows, {"inner": ["x1"], "together": ["t2", "t3", "t1"]})  # t1 only once

    def test_without_favourites_or_tags(self):
        self.favs, self.followed = [], []
        self.listed = [self.card("y2", "w2"), self.card("y7", "f9")]
        self.app.stash.tags = {"y7": ["A"]}
        # The favourites reel stays, empty and "unset", so the page says how to fill it
        self.assertEqual(self.rows(), {"inner": [], "discover": ["y2", "y7"]})  # w2 5, A 5: StashDB's order
        self.assertTrue(self.app.similar(SCENE, {"id": 1})["rows"][0]["unset"])
        self.app.stash.scenes[SCENE]["tags"] = []
        self.assertEqual(self.rows(), {"inner": [], "discover": ["y2", "y7"]})  # found through the cast
        self.app.stash.scenes[SCENE]["performers"] = []
        self.assertEqual(self.rows(), {"inner": []})

    def test_favourites_reel_with_nothing_found_is_left_out(self):
        self.listed = [self.card("y2", "w2")]
        rows = self.app.similar(SCENE, {"id": 1})["rows"]
        self.assertNotIn("inner", [r["key"] for r in rows])  # favourites, but no scene with them
        self.assertFalse(any(r.get("unset") for r in rows))

    def test_stashdb_trouble_leaves_the_rest(self):
        self.listed = [self.card("x1", "w1")]
        queries = self.app.stash.query_scenes

        def flaky(inp, ttl=300):
            return queries(dict(inp, fail="performers" not in inp), ttl)
        self.app.stash.query_scenes = flaky

        def down(*a, **k):
            raise d.ApiError(502, "StashDB is down")
        self.app.stash.query_scenes_many = down
        self.app.stash.find_many = down
        self.assertEqual(self.rows(), {"inner": ["x1"]})
        with self.assertRaises(d.ApiError):
            self.app.similar("nope")


class TagFeelings(unittest.TestCase):
    TAG = "aaaaaaaa-0000-0000-0000-000000000001"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.app = make_app(self.tmp.name)
        self.user = {"id": self.app.db.run(
            "INSERT INTO users(username, pw_salt, pw_hash, created) VALUES ('u', '', '', 0)")}

    def tearDown(self):
        self.tmp.cleanup()

    def test_one_feeling_per_tag(self):
        app, u = self.app, self.user
        for feeling in ("love", "like", "dislike", "hate"):
            self.assertEqual(app.set_tag_feeling(u, self.TAG, feeling),
                             [{"id": self.TAG, "name": "Tag 1", "feeling": feeling}])
        self.assertEqual(app.feelings(u), {self.TAG: -2})
        self.assertEqual(app.fav_tag_ids(u), [])                 # favourites: loved and liked
        app.set_tag_feeling(u, self.TAG, "love")
        self.assertEqual(app.fav_tag_ids(u), [self.TAG])
        self.assertEqual(app.set_tag_feeling(u, self.TAG, "neutral"), [])
        with self.assertRaises(d.ApiError):
            app.set_tag_feeling(u, "bbbbbbbb-0000-0000-0000-000000000001", "hate")

    def test_a_feeling_or_favourite_makes_discover_again(self):
        app, u = self.app, self.user
        app.discover_cache = {u["id"]: (1, {}), 99: (1, {})}
        app.set_tag_feeling(u, self.TAG, "love")
        self.assertEqual(list(app.discover_cache), [99])  # only theirs
        app.stash.set_favorite = lambda *a: None
        app.set_favorite("performer", self.TAG, True)
        self.assertEqual(app.discover_cache, {})         # favourites: everyone's

    def test_sommelier(self):
        app, u = self.app, self.user
        app.set_tag_feeling(u, self.TAG, "love")
        app.rare = {self.TAG: 0.5}
        app.discover_cache = {u["id"]: (1, {})}
        out = app.set_multiplier(u, self.TAG, 9)                    # at most TUNE_MAX
        self.assertEqual(out["tags"], [{"id": self.TAG, "name": "Tag 1", "feeling": "love", "multiplier": 4.0,
                                        "rarity": 0.5, "base": 2.0, "points": 8.0}])
        self.assertEqual(app.discover_cache, {})                    # Discover scores it anew
        self.assertFalse(out["on"])
        self.assertEqual(app.tuning(u), {})                         # off: kept, but doesn't count
        u["sommelier"] = 1
        self.assertEqual(app.tuning(u), {self.TAG: 4.0})
        self.assertEqual(app.set_multiplier(u, self.TAG, 0)["tags"][0]["multiplier"], d.TUNE_MIN)
        app.set_tag_feeling(u, self.TAG, "like")                    # a new feeling keeps it
        self.assertEqual(app.tuning(u), {self.TAG: d.TUNE_MIN})
        app.set_tag_feeling(u, self.TAG, "hate")                    # hated: never recommended anyway
        self.assertEqual(app.tuning(u), {})
        self.assertEqual(app.sommelier(u)["tags"], [])
        app.set_tag_feeling(u, self.TAG, "dislike")
        self.assertEqual(app.sommelier(u)["tags"][0]["base"], -5)  # however common
        self.assertEqual(app.set_multiplier(u, None, 1)["tags"][0]["multiplier"], 1)  # all back to 1
        self.assertEqual(app.tuning(u), {})
        with self.assertRaises(d.ApiError):
            app.set_multiplier(u, "bbbbbbbb-0000-0000-0000-000000000001", 2)  # no feeling for it
        app.forget_taste(u)
        self.assertIsNone(app.rare)                                 # read again from the counts

    def test_old_favourite_and_disliked_tags_move_over(self):
        path = self.app.db.path
        conn = self.app.db.conn
        for table in ("favorite_tags", "disliked_tags"):
            conn.execute(f"CREATE TABLE {table} (user_id INTEGER, tag_id TEXT, name TEXT, created INTEGER)")
        conn.execute("INSERT INTO favorite_tags VALUES (?, 'f', 'Fav', 0)", (self.user["id"],))
        conn.execute("INSERT INTO disliked_tags VALUES (?, 'd', 'Dis', 0)", (self.user["id"],))
        db = d.DB(path)
        OPEN.append(db)
        self.assertEqual(db.all("SELECT tag_id, feeling FROM tag_feelings ORDER BY tag_id"),
                         [{"tag_id": "d", "feeling": -1}, {"tag_id": "f", "feeling": 1}])
        self.assertEqual(db.all("SELECT name FROM sqlite_master WHERE name LIKE '%_tags'"), [])


class Rarity(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.app = make_app(self.tmp.name)
        self.calls = []

        def scene_counts(ids, ttl=0):
            self.calls.append(ids)
            return {t: {None: 1_000_000, "common": 333_000, "typical": 30_000, "rare": 50,
                        "gone": 0}[t] for t in ids}
        self.app.stash.scene_counts = scene_counts
        self.app.stash.tag_ids = lambda: ["common", "typical", "rare", "gone"]

    def tearDown(self):
        self.tmp.cleanup()

    def test_rarity(self):
        self.assertEqual(d.rarity(30_000, 1_000_000), 1.0)
        self.assertAlmostEqual(d.rarity(333_000, 1_000_000), 0.31, places=2)
        self.assertAlmostEqual(d.rarity(2_000, 1_000_000), 1.77, places=2)
        self.assertEqual(d.rarity(900_000, 1_000_000), d.RARITY_MIN)
        self.assertEqual(d.rarity(0, 1_000_000), d.RARITY_MAX)
        self.assertEqual(d.rarity(5, 100), 1.0)  # too few scenes to tell

    def test_counted_weekly(self):
        app = self.app
        self.assertEqual(app.rarities(), {})      # not counted yet: every tag weighs 1
        self.assertEqual(app.count_tags(now=1000), 4)
        self.assertEqual(self.calls, [[None, "common", "typical", "rare", "gone"]])
        rare = app.rarities()
        self.assertEqual(rare["typical"], 1.0)
        self.assertEqual((rare["gone"], round(rare["common"], 2)), (d.RARITY_MAX, 0.31))
        self.assertEqual(app.count_tags(now=1000 + d.TAG_COUNT_TTL - 1), 0)
        app.stash.tag_ids = lambda: ["common", "rare"]
        self.assertEqual(app.count_tags(now=1000 + d.TAG_COUNT_TTL + 1), 2)
        self.assertEqual(set(app.rarities()), {"common", "rare"})  # a tag that's gone, too

    def test_weigh_tags(self):
        rare = {"common": 0.5, "rare": 3.0}
        feel = {"common": 2, "rare": 1, "meh": -1}
        # loved and here too 10 * 0.5, liked 2 * 3; neutral (not known) 1; disliked -5 as it is
        self.assertEqual(d.weigh_tags(["common", "rare", "x", "meh"], feel, {"common", "x"}, rare),
                         (11.0, 1.0, 5, False))
        # Sommelier: after the rarity, any tag with a feeling (not a neutral one) by its multiplier
        tune = {"common": 2.0, "meh": 0.5, "x": 3.0}
        self.assertEqual(d.weigh_tags(["common", "rare", "x", "meh"], feel, {"common", "x"}, rare, tune),
                         (16.0, 1.0, 2.5, False))



class Images(unittest.TestCase):
    def test_only_stashdb_hosts(self):
        ok = d.Images.allowed
        self.assertTrue(ok("https://stashdb.org/images/x"))
        self.assertTrue(ok("https://cdn.stashdb.org/images/x"))
        self.assertFalse(ok("http://stashdb.org/images/x"))
        self.assertFalse(ok("https://stashdb.org.evil.example/x"))
        self.assertFalse(ok("https://evilstashdb.org/x"))
        self.assertFalse(ok("file:///etc/passwd"))


class Http(unittest.TestCase):
    """The real handler on a local port: sign-in, sessions and the request header check."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.app = make_app(self.tmp.name)
        self.server = d.Server(("127.0.0.1", 0), d.Handler, self.app)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.port = self.server.server_address[1]
        self.cookie = None

    def test_a_hung_up_client_prints_no_traceback(self):
        import io
        for error, printed in ((BrokenPipeError(), False), (ConnectionResetError(), False), (ValueError("bug"), True)):
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                try:
                    raise error
                except Exception:
                    self.server.handle_error(None, ("::1", 1))
            self.assertEqual("Traceback" in err.getvalue(), printed, error)

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.tmp.cleanup()

    def req(self, method, path, body=None, header=True):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        headers = {"Content-Type": "application/json"}
        if header:
            headers["X-Requested-With"] = "desireerr"
        if self.cookie:
            headers["Cookie"] = self.cookie
        conn.request(method, path, json.dumps(body) if body is not None else None, headers)
        resp = conn.getresponse()
        data = resp.read()
        if resp.getheader("Set-Cookie"):
            self.cookie = resp.getheader("Set-Cookie").split(";")[0]
        conn.close()
        return resp.status, (json.loads(data) if data and resp.getheader("Content-Type", "").startswith("application/json") else data)

    def test_setup_once_then_login(self):
        self.assertTrue(self.req("GET", "/api/status")[1]["setup_needed"])
        self.assertEqual(self.req("GET", "/api/requests")[0], 401)
        status, _ = self.req("POST", "/api/setup", {"username": "boss", "password": "password1", "setup_code": self.app.setup_code})
        self.assertEqual(status, 200)
        self.assertEqual(self.req("GET", "/api/status")[1]["user"]["username"], "boss")
        self.assertEqual(self.req("GET", "/api/requests")[0], 200)
        self.assertEqual(self.req("POST", "/api/setup", {"username": "x2", "password": "password1"})[0], 409)
        self.req("POST", "/api/logout")
        self.assertEqual(self.req("GET", "/api/requests")[0], 401)
        self.assertEqual(self.req("POST", "/api/login", {"username": "boss", "password": "nope"})[0], 401)
        self.assertEqual(self.req("POST", "/api/login", {"username": "BOSS", "password": "password1"})[0], 200)

    def test_setup_needs_the_code(self):
        self.assertEqual(len(self.app.setup_code), 8)
        status, body = self.req("POST", "/api/setup", {"username": "boss", "password": "password1", "setup_code": "nope"})
        self.assertEqual(status, 403)
        self.assertTrue(self.req("GET", "/api/status")[1]["setup_needed"])
        self.assertEqual(self.req("POST", "/api/setup", {"username": "boss", "password": "password1",
                                                         "setup_code": self.app.setup_code.upper()})[0], 200)
        self.assertFalse((self.app.data_dir / "setup-code").exists())

    def test_writes_need_the_header(self):
        self.assertEqual(self.req("POST", "/api/setup", {"username": "boss", "password": "password1", "setup_code": self.app.setup_code}, header=False)[0], 403)

    def test_images_need_a_session(self):
        self.assertEqual(self.req("GET", "/img?u=https%3A%2F%2Fstashdb.org%2Fimages%2Fx")[0], 401)

    def test_pages_and_static_files(self):
        status, page = self.req("GET", "/scene/whatever")
        self.assertEqual(status, 200)
        self.assertIn(b"<title>Desireerr</title>", page)
        self.assertEqual(self.req("GET", "/static/app.js")[0], 200)
        self.assertEqual(self.req("GET", "/static/../desireerr.py")[0], 404)

    def test_nothing_frames_it_unless_allowed(self):
        def headers(path, host):
            conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
            conn.request("GET", path, headers={"Host": host})
            resp = conn.getresponse()
            resp.read()
            conn.close()
            return resp.getheader("Content-Security-Policy") or "", resp.getheader("X-Frame-Options")
        with unittest.mock.patch.dict(os.environ, {"DESIREERR_FRAME_ANCESTORS": ""}):
            csp, xfo = headers("/", "box.example:5056")
            self.assertTrue(csp.endswith("frame-ancestors 'none'"), csp)  # the default
            self.assertIsNone(xfo)
        with unittest.mock.patch.dict(os.environ, {"DESIREERR_FRAME_ANCESTORS": "same-host"}):
            self.assertIn("frame-ancestors http://box.example:*;", headers("/", "box.example:5056")[0] + ";")
            self.assertIn("frame-ancestors http://[fd00::1]:*", headers("/", "[fd00::1]:5056")[0])
            self.assertIn("frame-ancestors 'none'", headers("/", "bad host")[0])
            self.assertIn("frame-ancestors http://box.tail1234.ts.net:* http://*.tail1234.ts.net:*;",
                          headers("/", "box.tail1234.ts.net:15056")[0] + ";")
            self.assertEqual(headers("/api/status", "box.example:5056")[1], "DENY")
        with unittest.mock.patch.dict(os.environ, {"DESIREERR_FRAME_ANCESTORS":
                                                   "https://start.example, http://*.lan:* nonsense; x"}):
            self.assertIn("frame-ancestors https://start.example http://*.lan:*;",
                          headers("/", "box.example:5056")[0] + ";")  # only origins get through

    def test_users_cannot_reach_admin_routes(self):
        self.req("POST", "/api/setup", {"username": "boss", "password": "password1", "setup_code": self.app.setup_code})
        self.assertEqual(self.req("POST", "/api/users", {"username": "guest", "password": "password1"})[0], 200)
        self.req("POST", "/api/logout")
        self.req("POST", "/api/login", {"username": "guest", "password": "password1"})
        self.assertEqual(self.req("GET", "/api/settings")[0], 403)
        self.assertEqual(self.req("POST", "/api/follow", {"kind": "performer", "id": SCENE, "follow": True})[1],
                         {"followed": True, "since": d.today()})  # anyone: their own saved search
        self.assertEqual(self.req("POST", "/api/favorite", {"kind": "performer", "id": SCENE, "favorite": True})[0], 403)
        self.assertEqual(self.req("POST", "/api/notify-test")[0], 403)
        self.assertEqual(self.req("POST", "/api/requests/search-stalled")[0], 403)

    def test_saved_searches_over_http(self):
        self.req("POST", "/api/setup", {"username": "boss", "password": "password1", "setup_code": self.app.setup_code})
        status, w = self.req("POST", "/api/watches", {"name": "Mine", "query": f"tags={TAG}"})
        self.assertEqual((status, w["since"]), (200, d.today()))
        self.assertEqual(self.req("PUT", f"/api/watches/{w['id']}", {"ask_first": True})[1]["ask_first"], 1)
        self.assertEqual(len(self.req("GET", "/api/watches")[1]["watches"]), 1)
        self.req("POST", "/api/users", {"username": "guest", "password": "password1"})
        self.req("POST", "/api/logout")
        self.req("POST", "/api/login", {"username": "guest", "password": "password1"})
        self.assertEqual(self.req("GET", "/api/watches")[1]["watches"], [])
        self.assertEqual(self.req("DELETE", f"/api/watches/{w['id']}")[0], 404)

    def test_favourite_tags_over_http(self):
        self.req("POST", "/api/setup", {"username": "boss", "password": "password1", "setup_code": self.app.setup_code})
        status, out = self.req("POST", "/api/tag-feelings", {"id": TAG, "feeling": "love"})
        self.assertEqual((status, out["tags"]), (200, [{"id": TAG, "name": "Tag 1", "feeling": "love"}]))
        self.assertEqual(self.req("GET", "/api/status")[1]["fav_tags"], [{"id": TAG, "name": "Tag 1"}])

    def test_sommelier_over_http(self):
        self.req("POST", "/api/setup", {"username": "boss", "password": "password1", "setup_code": self.app.setup_code})
        self.req("POST", "/api/tag-feelings", {"id": TAG, "feeling": "love"})
        self.assertEqual(self.req("GET", "/api/status")[1]["user"]["sommelier"], 0)
        self.assertEqual(self.req("POST", "/api/prefs", {"sommelier": True})[0], 200)
        self.assertEqual(self.req("GET", "/api/status")[1]["user"]["sommelier"], 1)
        status, out = self.req("POST", "/api/sommelier", {"id": TAG, "multiplier": 1.5})
        self.assertEqual((status, out["on"], out["tags"][0]["multiplier"]), (200, True, 1.5))
        self.assertEqual(self.req("POST", "/api/sommelier", {"id": TAG, "multiplier": "lots"})[0], 400)
        self.assertEqual(self.req("POST", "/api/sommelier", {"reset": True})[1]["tags"][0]["multiplier"], 1)
        self.assertEqual(self.req("POST", "/api/taste-cache")[0], 200)
        self.assertEqual(self.req("POST", "/api/prefs", {})[0], 400)
        self.req("POST", "/api/tag-feelings", {"id": TAG, "feeling": "hate"})
        status, out = self.req("GET", "/api/status")
        self.assertEqual((out["fav_tags"], out["tag_feelings"]), ([], [{"id": TAG, "name": "Tag 1", "feeling": "hate"}]))
        self.assertEqual(self.req("GET", f"/api/tag/{TAG}")[1]["feeling"], "hate")
        self.assertEqual(self.req("POST", "/api/tag-feelings", {"id": "x\" evil", "feeling": "love"})[0], 400)
        self.assertEqual(self.req("POST", "/api/tag-feelings", {"id": TAG, "feeling": "meh"})[0], 400)

    def test_status_remembers_where_the_app_is_opened(self):
        self.req("POST", "/api/setup", {"username": "boss", "password": "password1", "setup_code": self.app.setup_code})
        self.req("GET", "/api/status")
        self.assertEqual(self.app.db.setting("seen_origin"), f"http://127.0.0.1:{self.port}")


class Base(unittest.TestCase):
    """An app with a Whisparr that takes any scene, an admin, a user and an ntfy topic."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.added, self.commands, self.puts = [], [], []
        self.movies = {}
        routes = {
            ("GET", "movie"): [],
            ("GET", "lookup/scene"): self.lookup,
            ("POST", "movie"): self.add_movie,
            ("POST", "command"): lambda b, p: self.commands.append(b) or {},
            ("GET", "qualityprofile"): [{"id": 1, "name": "Any"}],
            ("GET", "rootfolder"): [{"path": "/x/HD"}],
            ("GET", "studio"): [{"qualityProfileId": 1}],
        }
        self.unknown = set()     # scenes Whisparr's metadata doesn't have
        self.app = make_app(self.tmp.name, routes)
        self.app.db.set_settings({"notify_topic": "topic", "notify_server": "http://ntfy"})
        self.admin = self.user_row(self.app.create_user("boss", "password1", is_admin=True))
        self.user = self.user_row(self.app.create_user("guest", "password1"))

    def tearDown(self):
        self.tmp.cleanup()

    def user_row(self, uid):
        return self.app.db.one("SELECT id, username, is_admin, auto_approve FROM users WHERE id = ?", (uid,))

    def lookup(self, body, params):
        sid = params["term"][6:]
        if sid in self.unknown:
            return []
        return [{"foreignId": sid, "movie": {"title": "A scene", "foreignId": sid, "itemType": "scene"}}]

    def add_movie(self, body, params):
        self.added.append(body)
        mid = 40 + len(self.added)
        self.movies[mid] = dict(body, id=mid)
        self.app.whisparr.routes[("GET", f"movie/{mid}")] = lambda b, p: dict(self.movies[mid])
        self.app.whisparr.routes[("PUT", f"movie/{mid}")] = lambda b, p: self.puts.append(b) or b
        return {"id": mid}

    def events(self):
        return [b["title"] for _, b in self.app.pushes]

    def make_available(self, sid, added="2026-11-07T10:00:00Z", path="/mnt/storage/XXX/HD/a/a.mp4"):
        self.app.whisparr.index[sid].update(has_file=True, file_added=added, path=path)


class WebPushing(Base):
    """Pushes to devices: what a subscription may be, the encryption, and who hears what."""

    ENDPOINT = "https://fcm.googleapis.com/fcm/send/abc"

    def device(self, endpoint=None):
        """A browser's side of a subscription: its keys, as the page sends them."""
        c = d.push_crypto()
        ec, sr = c["ec"], c["serialization"]
        key = ec.generate_private_key(ec.SECP256R1())
        auth = os.urandom(16)
        pub = key.public_key().public_bytes(sr.Encoding.X962, sr.PublicFormat.UncompressedPoint)
        return key, auth, {"endpoint": endpoint or self.ENDPOINT,
                           "keys": {"p256dh": d.b64url(pub), "auth": d.b64url(auth)}}

    def setUp(self):
        super().setUp()
        self.web = self.app.notify.web
        self.sent = []
        self.web.deliver = lambda sub, data: self.sent.append((sub["user_id"], json.loads(data))) or ""
        self.app.db.set_settings({"notify_topic": "", "notify_events": "pending,approved,available,failed"})

    def test_subscriptions_only_to_known_push_services(self):
        _, _, sub = self.device()
        self.web.subscribe(self.user["id"], dict(sub, label="  My   phone "))
        self.assertEqual([x["label"] for x in self.web.devices(self.user["id"])], ["My phone"])
        for bad in ("http://fcm.googleapis.com/x", "https://localhost/x", "https://169.254.169.254/x",
                    "https://fcm.googleapis.com.evil.example/x", "https://u@fcm.googleapis.com/x",
                    "https://fcm.googleapis.com:8443/x", "https://[::1/x"):
            with self.assertRaises(d.ApiError, msg=bad):
                self.web.subscribe(self.user["id"], dict(sub, endpoint=bad))
        with self.assertRaises(d.ApiError):
            self.web.subscribe(self.user["id"], {"endpoint": self.ENDPOINT, "keys": {"p256dh": "x", "auth": "y"}})

    def test_resubscribing_keeps_one_device_and_the_limit_holds(self):
        _, _, sub = self.device()
        self.web.subscribe(self.user["id"], sub)
        self.web.subscribe(self.user["id"], sub)
        self.assertEqual(len(self.web.devices(self.user["id"])), 1)
        for i in range(d.PUSH_DEVICES - 1):
            self.web.subscribe(self.user["id"], self.device(f"https://fcm.googleapis.com/{i}")[2])
        with self.assertRaises(d.ApiError):
            self.web.subscribe(self.user["id"], self.device("https://fcm.googleapis.com/more")[2])

    def test_removing_is_for_your_own_devices(self):
        self.web.subscribe(self.user["id"], self.device()[2])
        mine = self.web.devices(self.user["id"])[0]["id"]
        self.web.remove(self.admin["id"], mine)
        self.assertEqual(len(self.web.devices(self.user["id"])), 1)
        self.web.remove(self.user["id"], mine)
        self.assertEqual(self.web.devices(self.user["id"]), [])

    def test_encrypted_the_way_a_browser_decrypts(self):
        key, auth, sub = self.device()
        body = self.web.encrypt({"p256dh": sub["keys"]["p256dh"], "auth": sub["keys"]["auth"]}, b'{"title":"Hi"}')
        c = d.push_crypto()
        ec, hashes, sr = c["ec"], c["hashes"], c["serialization"]
        salt, size, idlen = body[:16], int.from_bytes(body[16:20], "big"), body[20]
        as_public, sealed = body[21:21 + idlen], body[21 + idlen:]
        self.assertEqual((size, idlen), (4096, 65))
        ua = key.public_key().public_bytes(sr.Encoding.X962, sr.PublicFormat.UncompressedPoint)
        shared = key.exchange(ec.ECDH(), ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), as_public))
        ikm = c["HKDF"](hashes.SHA256(), 32, auth, b"WebPush: info\0" + ua + as_public).derive(shared)
        cek = c["HKDF"](hashes.SHA256(), 16, salt, b"Content-Encoding: aes128gcm\0").derive(ikm)
        nonce = c["HKDF"](hashes.SHA256(), 12, salt, b"Content-Encoding: nonce\0").derive(ikm)
        self.assertEqual(c["AESGCM"](cek).decrypt(nonce, sealed, None), b'{"title":"Hi"}\x02')

    def test_vapid_header_is_signed_by_the_servers_key(self):
        auth = self.web.vapid(self.ENDPOINT)
        token, key = auth[len("vapid t="):].split(", k=")
        self.assertEqual(key, self.web.public_key())
        head, claims, sig = token.split(".")
        c = d.push_crypto()
        ec, hashes, sr = c["ec"], c["hashes"], c["serialization"]
        raw = d.unb64url(sig)
        from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
        self.web.private_key().public_key().verify(
            encode_dss_signature(int.from_bytes(raw[:32], "big"), int.from_bytes(raw[32:], "big")),
            f"{head}.{claims}".encode(), ec.ECDSA(hashes.SHA256()))
        self.assertEqual(json.loads(d.unb64url(claims))["aud"], "https://fcm.googleapis.com")
        # the key survives a restart: a new object reads the saved one
        self.assertEqual(d.WebPush(self.app.db).public_key(), self.web.public_key())

    def test_who_hears_what(self):
        other = self.user_row(self.app.create_user("other", "password1"))
        for u in (self.admin, self.user, other):
            self.web.subscribe(u["id"], self.device(f"https://fcm.googleapis.com/{u['id']}")[2])
        r = self.app.request_scene(self.user, SCENE)           # waiting: the admin hears, the asker doesn't
        self.assertEqual([u for u, _ in self.sent], [self.admin["id"]])
        self.assertEqual(self.sent[0][1]["url"], "/requests")
        self.sent.clear()
        self.app.approve(self.admin, r["id"])                  # approved: the asker, not the admin who did it
        self.assertEqual([u for u, _ in self.sent], [self.user["id"]])

    def test_not_discreet_names_the_scene_and_links_to_it(self):
        self.app.db.set_settings({"notify_discreet": "0"})
        self.web.subscribe(self.admin["id"], self.device()[2])
        self.app.request_scene(self.user, SCENE)
        (_, data), = self.sent
        self.assertEqual((data["title"], data["url"], data["tag"]), ("New Scene Request", f"/scene/{SCENE}", "request-1"))
        self.assertIn("A scene", data["body"])

    def test_a_forgotten_device_is_dropped(self):
        del self.web.deliver
        self.web.subscribe(self.user["id"], self.device()[2])
        error = d.urllib.error.HTTPError(self.ENDPOINT, 410, "Gone", {}, None)
        with unittest.mock.patch.object(d.urllib.request, "urlopen", side_effect=error):
            with self.assertRaises(d.ApiError):
                self.web.test(self.user["id"])
        self.assertEqual(self.web.devices(self.user["id"]), [])

    def test_stalled_goes_to_admins_and_to_whoever_asked(self):
        other = self.user_row(self.app.create_user("other", "password1"))
        rows = [{"user_id": self.user["id"], "id": 1}, {"user_id": other["id"], "id": 2}]
        got = self.web.stalled_audience(rows)
        self.assertEqual({u: [r["id"] for r in rs] for u, rs in got.items()},
                         {self.admin["id"]: [1, 2], self.user["id"]: [1], other["id"]: [2]})


class Notifications(Base):
    def test_discreet_by_default(self):
        self.app.db.set_settings({"seen_origin": "http://box:5056", "tab_title": "Notes"})
        self.app.request_scene(self.user, SCENE)
        (server, body), = self.app.pushes
        self.assertEqual(server, "http://ntfy")
        self.assertEqual(body, {"topic": "topic", "title": "Notes", "message": "A request is waiting for approval.",
                                "click": "http://box:5056/requests"})

    def test_like_seerr_when_not_discreet(self):
        self.app.db.set_settings({"notify_discreet": "0", "app_url": "https://desire.example/"})
        r = self.app.request_scene(self.user, SCENE)
        body = self.app.pushes[0][1]
        self.assertEqual(body["title"], "New Scene Request")
        self.assertEqual(body["message"], "A scene\nStudio · 2026-11-01\n\nRequested by: guest")
        self.assertEqual(body["attach"], "https://cdn.stashdb.org/a?size=600")
        self.assertEqual(body["click"], f"https://desire.example/scene/{SCENE}")
        self.app.db.set_settings({"notify_events": "declined"})
        self.app.decline(self.admin, r["id"])
        self.assertEqual(self.app.pushes[1][1]["title"], "Scene Request Declined")
        self.assertIn("Declined by: boss", self.app.pushes[1][1]["message"])

    def test_chosen_events_only(self):
        self.app.request_scene(self.admin, SCENE)          # "auto": off by default
        self.assertEqual(self.app.pushes, [])
        self.app.db.set_settings({"notify_events": "auto"})
        self.app.request_scene(self.admin, OTHER)
        self.assertEqual(len(self.app.pushes), 1)

    def test_failed_request(self):
        self.unknown.add(SCENE)
        with self.assertRaises(d.NotInWhisparr):
            self.app.request_scene(self.admin, SCENE)
        self.assertEqual(self.app.pushes[0][1]["message"], "A request failed.")

    def test_no_topic_no_push(self):
        self.app.db.set_settings({"notify_topic": "", "notify_server": ""})
        self.app.request_scene(self.user, SCENE)
        self.assertEqual(self.app.pushes, [])

    def test_no_topic_no_pushes(self):
        self.app.db.set_settings({"notify_topic": "", "notify_server": ""})
        self.app.request_scene(self.user, SCENE)
        self.assertEqual(self.app.pushes, [])

    def test_ntfy_from_init(self):
        app = self.app
        app.db.set_settings({"notify_topic": "", "notify_server": ""})
        self.assertIn("ntfy: pushes go to http://localhost:2586",
                      d.init(app, ntfy_server="http://localhost:2586/", ntfy_topic="abc"))
        app.request_scene(self.user, SCENE)
        self.assertEqual((app.pushes[0][0], app.pushes[0][1]["topic"]), ("http://localhost:2586", "abc"))
        self.assertIn("ntfy: up to date", d.init(app, ntfy_server="http://localhost:2586", ntfy_topic="abc"))
        d.init(app, ntfy_topic="new")                                   # given before: replaced
        self.assertEqual((app.db.setting("notify_server"), app.db.setting("notify_topic")), ("https://ntfy.sh", "new"))
        app.db.set_settings({"notify_topic": "mine"})                    # set in Settings: kept
        self.assertIn("ntfy: keeps the topic set in Desireerr", d.init(app, ntfy_topic="newer"))
        self.assertEqual(app.db.setting("notify_topic"), "mine")

    def test_whisparr_key_from_its_config(self):
        conf = Path(self.tmp.name) / "whisparr" / "config.xml"
        conf.parent.mkdir()
        conf.write_text("<Config><ApiKey>abc123</ApiKey></Config>")
        self.assertEqual(d.whisparr_config_key(), "")
        with unittest.mock.patch.dict(os.environ, {"DESIREERR_WHISPARR_CONFIG": str(conf)}):
            self.assertEqual(d.whisparr_config_key(), "abc123")
        with unittest.mock.patch.object(d, "WHISPARR_CONFIGS", [Path(self.tmp.name) / "none.xml", conf]):
            self.assertEqual(d.whisparr_config_key(), "abc123")

    def test_available_once_and_only_when_new(self):
        self.app.request_scene(self.admin, SCENE)
        self.app.request_scene(self.admin, OTHER)
        recent = time_iso(d.now() - 3600)
        self.make_available(SCENE, added=recent)
        self.make_available(OTHER, added="2025-01-01T00:00:00Z")   # from before pushes existed
        self.app.check_requests()
        self.app.check_requests()
        self.assertEqual(self.events(), ["Desireerr"])
        self.assertEqual(self.app.pushes[0][1]["message"], "A request is ready.")
        notified = {r["scene_id"]: r["notified"] for r in self.app.db.all("SELECT * FROM requests")}
        self.assertEqual(notified, {SCENE: "available", OTHER: "available"})


def time_iso(ts):
    return d.datetime.fromtimestamp(ts, d.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.123Z")


class Stalled(Base):
    def setUp(self):
        super().setUp()
        self.app.db.set_settings({"notify_discreet": "0", "stall_days": "7"})
        self.rid = self.app.request_scene(self.admin, SCENE)["id"]
        self.age(8)
        hour = unittest.mock.patch.object(d, "STALLED_HOUR", 0)    # any time of day will do
        hour.start()
        self.addCleanup(hour.stop)

    def next_day(self):
        self.app.db.set_settings({"stalled_pushed": "2000-01-01"})

    def age(self, days):
        self.app.db.run("UPDATE requests SET created = ?, decided_at = ?", (d.now() - days * 86400,) * 2)

    def test_stalled_after_the_set_days(self):
        self.assertEqual(self.app.request_row(self.rid)["stalled_days"], 8)
        self.age(6)
        self.assertEqual(self.app.request_row(self.rid)["stalled_days"], 0)

    def test_downloading_is_not_stalled(self):
        self.app.whisparr.queue[self.app.whisparr.index[SCENE]["id"]] = {"progress": 5, "status": "", "timeleft": ""}
        self.assertEqual(self.app.request_row(self.rid)["stalled_days"], 0)

    def test_pushed_once_then_again_after_a_new_search(self):
        self.app.check_requests()
        self.next_day()
        self.app.check_requests()
        self.assertEqual(self.events(), ["Scene Request Still Waiting"])
        self.assertEqual(self.app.pushes[0][1]["message"], "A scene · Studio\n\nNo release found in 8 days or more.")
        self.app.search_again([self.app.request_row(self.rid)])
        self.assertEqual(self.commands[-1], {"name": "MoviesSearch", "movieIds": [41]})
        row = self.app.request_row(self.rid)
        self.assertEqual((row["stalled_days"], row["notified"]), (0, ""))
        self.app.db.run("UPDATE requests SET searched_at = ?", (d.now() - 8 * 86400,))
        self.next_day()
        self.app.check_requests()
        self.assertEqual(len(self.app.pushes), 2)

    def test_one_push_a_day(self):
        self.app.check_requests()
        self.app.request_scene(self.admin, OTHER)
        self.app.db.run("UPDATE requests SET created = ?, decided_at = ? WHERE scene_id = ?",
                        (d.now() - 9 * 86400,) * 2 + (OTHER,))
        self.app.check_requests()                         # stalled the same day: tomorrow
        self.assertEqual(len(self.app.pushes), 1)
        self.next_day()
        self.app.check_requests()
        self.assertEqual(self.events(), ["Scene Request Still Waiting"] * 2)
        self.assertIn("9 days or more", self.app.pushes[1][1]["message"])

    def test_names_them_all_in_one(self):
        self.app.request_scene(self.admin, OTHER)
        self.age(9)
        self.app.check_requests()
        (_, body), = self.app.pushes
        self.assertEqual(body["title"], "2 Scene Requests Still Waiting")
        self.assertEqual(body["message"], "A scene · Studio\nA scene · Studio\n\nNo release found in 9 days or more.")

    def test_not_before_the_hour(self):
        with unittest.mock.patch.object(d, "STALLED_HOUR", 24):
            self.app.check_requests()
        self.assertEqual((self.app.pushes, self.app.request_row(self.rid)["notified"]), ([], ""))

    def test_discreet_summary(self):
        self.app.db.set_settings({"notify_discreet": "1", "app_url": "http://box:5056"})
        self.app.request_scene(self.admin, OTHER)
        self.age(9)
        self.app.check_requests()
        self.assertEqual(self.app.pushes[0][1], {"topic": "topic", "title": "Desireerr",
                                                 "message": "2 requests have no release yet.",
                                                 "click": "http://box:5056/requests?filter=stalled"})

    def test_stalled_tab(self):
        self.app.request_scene(self.admin, OTHER)            # new: not stalled
        listed = self.app.list_requests(self.admin, "stalled", 1)
        self.assertEqual((listed["count"], listed["requests"][0]["id"]), (1, self.rid))
        self.assertEqual(self.app.list_requests(self.admin, "approved", 1)["count"], 2)

    def test_give_up(self):
        row = self.app.give_up(self.admin, self.rid)
        self.assertEqual((row["status"], row["state"]["status"]), ("abandoned", "abandoned"))
        self.assertFalse(self.puts[-1]["monitored"])
        self.assertFalse(self.app.whisparr.index[SCENE]["monitored"])
        with self.assertRaises(d.ApiError):
            self.app.give_up(self.admin, self.rid)
        # and it can be asked for again
        self.app.whisparr.routes[("GET", "movie")] = [{"id": 41, "stashId": SCENE}]
        self.movies[41]["monitored"] = False
        again = self.app.request_scene(self.admin, SCENE)
        self.assertEqual(again["state"]["status"], "processing")

    def test_search_again_needs_a_waiting_request(self):
        self.make_available(SCENE)
        with self.assertRaises(d.ApiError):
            self.app.search_again([self.app.request_row(self.rid)])


class Watches(Base):
    def setUp(self):
        super().setUp()
        self.app.stash.listed = [card(SCENE, "2026-11-07T10:00:00Z"), card(OTHER, "2026-11-06T10:00:00Z")]

    def save(self, user=None, **kw):
        body = {"name": "Mine", "query": f"tags={TAG}&not_tags={TAG2}&page=4&sort=TITLE", "since": "2026-11-01"}
        body.update(kw)
        return self.app.save_watch(user or self.admin, body)

    def test_needs_a_filter(self):
        with self.assertRaises(d.ApiError):
            self.save(query=f"not_tags={TAG}&sort=DATE")
        w = self.save()
        self.assertEqual(w["query"], f"tags={TAG}&not_tags={TAG2}")   # filters only

    def test_requests_matches_as_its_owner(self):
        self.app.scene_tags = lambda ids: {SCENE: [TAG], OTHER: [TAG, TAG2]}   # OTHER is left out
        w = self.save()
        out = self.app.check_watch(w["id"])
        self.assertEqual(out, {"found": 1, "requested": 1, "waiting": 0})
        q = self.app.stash.queries[0]
        self.assertEqual((q["sort"], q["per_page"], q["date"]), ("UPDATED_AT", 100,
                         {"value": "2026-10-31", "modifier": "GREATER_THAN"}))
        r = self.app.db.one("SELECT * FROM requests")
        self.assertEqual((r["scene_id"], r["status"], r["via"], r["watch_id"]), (SCENE, "approved", "Mine", w["id"]))
        self.assertEqual(self.app.pushes[0][1]["message"], "A saved search made a request.")
        # the next check finds nothing new and asks for nothing twice
        self.assertEqual(self.app.check_watch(w["id"]), {"found": 0, "requested": 0, "waiting": 0})
        self.assertEqual(self.app.db.one("SELECT cursor FROM watches")["cursor"], "2026-11-07T10:00:00Z")

    def test_skips_wanted_and_asked_for(self):
        self.app.request_scene(self.user, SCENE)            # already asked for
        self.app.whisparr.index[OTHER] = {"id": 9, "monitored": True, "has_file": False}
        self.app.check_watch(self.save()["id"])
        self.assertEqual(self.app.db.one("SELECT COUNT(*) AS n FROM requests")["n"], 1)

    def test_ask_first_and_plain_users_leave_them_pending(self):
        self.app.check_watch(self.save(ask_first=True)["id"])
        self.assertEqual({r["status"] for r in self.app.db.all("SELECT * FROM requests")}, {"pending"})
        self.app.db.run("DELETE FROM requests")
        self.app.check_watch(self.save(user=self.user, name="Theirs")["id"])
        rows = self.app.db.all("SELECT * FROM requests")
        self.assertEqual({(r["status"], r["user_id"]) for r in rows}, {("pending", self.user["id"])})
        self.assertEqual(self.added, [])

    def test_scene_unknown_to_whisparr_is_tried_again(self):
        self.unknown.add(SCENE)
        w = self.save()
        self.assertEqual(self.app.check_watch(w["id"])["waiting"], 1)
        self.assertIsNone(self.app.db.one("SELECT * FROM requests WHERE scene_id = ?", (SCENE,)))
        self.assertNotIn("Scene Request Failed", self.events())
        self.unknown.clear()
        self.assertEqual(self.app.check_watch(w["id"])["requested"], 1)

    def test_gives_up_on_a_scene_after_two_weeks(self):
        self.unknown.add(SCENE)
        w = self.save()
        self.app.check_watch(w["id"])
        self.app.db.run("UPDATE watch_scenes SET seen = ? WHERE scene_id = ?", (d.now() - 15 * 86400, SCENE))
        self.assertEqual(self.app.check_watch(w["id"])["waiting"], 0)
        self.assertEqual(self.app.db.one("SELECT done FROM watch_scenes WHERE scene_id = ?", (SCENE,))["done"], 2)

    def test_whisparr_down_is_kept_and_retried(self):
        w = self.save()
        self.app.whisparr.routes.pop(("POST", "movie"))
        with self.assertRaises(d.ApiError):
            self.app.check_watch(w["id"])
        self.assertIn("unexpected", self.app.db.one("SELECT error FROM watches")["error"])
        self.assertEqual(self.app.db.one("SELECT COUNT(*) AS n FROM requests")["n"], 0)
        self.app.whisparr.routes[("POST", "movie")] = self.add_movie
        self.assertEqual(self.app.check_watch(w["id"])["requested"], 2)
        self.assertEqual(self.app.db.one("SELECT error FROM watches")["error"], "")

    def test_pages_until_what_was_seen(self):
        self.app.stash.listed = [card(f"{n:08d}-0000-0000-0000-000000000000", f"2026-11-07T{23 - n // 10:02d}:00:00Z")
                                 for n in range(150)]
        w = self.save()
        self.assertEqual(self.app.check_watch(w["id"])["found"], 150)
        self.assertEqual(len(self.app.stash.queries), 2)
        self.app.stash.queries.clear()
        self.app.check_watch(w["id"])
        self.assertEqual(len(self.app.stash.queries), 1)     # the first page reaches the cursor

    def test_due_ones_only(self):
        w = self.save()
        self.app.check_watches()
        self.assertEqual(len(self.app.stash.queries), 1)
        self.app.check_watches()
        self.assertEqual(len(self.app.stash.queries), 1)      # checked within the hour
        self.app.save_watch(self.admin, {"enabled": False}, w["id"])
        self.app.db.run("UPDATE watches SET checked = 0")
        self.app.check_watches()
        self.assertEqual(len(self.app.stash.queries), 1)      # paused

    def test_only_owners_and_admins(self):
        w = self.save(user=self.user)
        other = self.user_row(self.app.create_user("other", "password1"))
        with self.assertRaises(d.ApiError):
            self.app.watch(other, w["id"])
        self.assertEqual(self.app.watch(self.admin, w["id"])["id"], w["id"])
        self.assertEqual([x["name"] for x in self.app.watches(other)], [])


TAG = "aaaaaaaa-0000-0000-0000-000000000001"
TAG2 = "aaaaaaaa-0000-0000-0000-000000000002"


def card(sid, updated):
    return dict(scene(sid), updated=updated)


def cast(sid, *genders, tags=()):
    """A scene card with performers of these genders and these tag IDs."""
    return dict(scene(sid), performers=[{"performer": {"id": f"p{i}", "name": f"P{i}", "gender": g}}
                                        for i, g in enumerate(genders)],
                tags=[{"id": t} for t in tags])


class SceneKinds(unittest.TestCase):
    def test_from_tags(self):
        self.assertEqual([d.tag_kind(n) for n in ("Straight", "Lesbian", "Gay", "Bisexual", "Transgender (Female)",
                                                   "Twosome (Straight)", "Orgy (Mixed)", "Threesome (BGG)",
                                                   "Foursome (BBGT)", "Trans Fucks Female", "Fivesome (Gay)",
                                                   "Solo Female", "Solo Male", "Threesome", "Gangbang")],
                         ["straight", "lesbian", "gay", "bi", "trans", "straight", "straight", "straight",
                          "trans", "trans", "gay", "solo_f", "solo_m", None, None])

    def test_from_performers(self):
        kind = d.scene_kind
        self.assertEqual(kind(["FEMALE", "MALE"], set()), "straight")
        self.assertEqual(kind(["FEMALE", "FEMALE"], set()), "lesbian")
        self.assertEqual(kind(["FEMALE"], set()), "solo_f")
        self.assertEqual(kind(["FEMALE"], set(), male_act=True), "straight")    # POV: the man isn't credited
        self.assertEqual(kind(["MALE", "MALE"], set()), "gay")
        self.assertEqual(kind(["MALE"], set()), "solo_m")
        self.assertEqual(kind(["MALE", "TRANSGENDER_FEMALE"], set()), "trans")
        self.assertEqual(kind(["MALE", "NON_BINARY"], set()), "solo_m")          # non-binary: no kind
        self.assertIsNone(kind([], set()))

    def test_tags_first(self):
        kind = d.scene_kind
        self.assertEqual(kind(["FEMALE", "FEMALE"], {"straight"}), "straight")
        self.assertEqual(kind(["FEMALE", "FEMALE", "MALE"], {"lesbian"}), "straight")  # a man takes part
        self.assertEqual(kind(["FEMALE", "MALE", "MALE"], {"gay"}), "bi")
        self.assertEqual(kind(["FEMALE", "MALE"], {"straight", "trans"}), "trans")


class Content(Base):
    def setUp(self):
        super().setUp()
        self.app.stash.kinds = {"t-straight": "straight", "t-blowjob": "male"}
        self.app.stash.listed = [
            cast("s-straight", "FEMALE", "MALE"),
            cast("s-pov", "FEMALE", tags=["t-blowjob"]),
            cast("s-lesbian", "FEMALE", "FEMALE"),
            cast("s-tagged", "FEMALE", "FEMALE", tags=["t-straight"]),
            cast("s-gay", "MALE", "MALE"),
            cast("s-trans", "TRANSGENDER_FEMALE", "MALE"),
            cast("s-solo", "FEMALE"),
            cast("s-unknown"),
        ]

    def browse(self):
        self.admin = self.app.db.one("SELECT * FROM users WHERE id = ?", (self.admin["id"],))
        return [sc["id"] for sc in self.app.browse_scenes({"sort": "DATE"}, self.admin)["scenes"]]

    def test_everything_until_picked(self):
        self.assertEqual(len(self.browse()), 8)

    def test_straight_man(self):
        self.app.set_content(self.admin, "straight_man", ["gay"])            # not an extra of it
        self.assertEqual(self.browse(), ["s-straight", "s-pov", "s-tagged", "s-solo", "s-unknown"])
        self.app.set_content(self.admin, "straight_man", ["lesbian"])
        self.assertIn("s-lesbian", self.browse())

    def test_gay_man_and_custom(self):
        self.app.set_content(self.admin, "gay_man")
        self.assertEqual(self.browse(), ["s-gay", "s-unknown"])
        self.app.set_content(self.admin, "custom", ["trans", "nonsense"])
        self.assertEqual(self.browse(), ["s-trans", "s-unknown"])
        self.assertEqual(self.app.db.one("SELECT content FROM users WHERE id = ?", (self.admin["id"],))["content"], "trans")

    def test_everything_hides_nothing(self):
        self.app.set_content(self.admin, "everything")
        self.assertIsNone(self.app.shown_kinds(self.admin))
        self.assertEqual(len(self.browse()), 8)

    def test_bad_choices(self):
        for orientation, kinds in (("pirate", []), ("custom", []), ("custom", ["nonsense"])):
            with self.assertRaises(d.ApiError):
                self.app.set_content(self.admin, orientation, kinds)

    def test_performers_of_hidden_kinds_only(self):
        self.app.set_content(self.admin, "straight_man")
        kinds = self.app.shown_kinds(self.admin)
        self.assertEqual([g for g in ("FEMALE", "MALE", "TRANSGENDER_FEMALE", "NON_BINARY", None)
                          if self.app.shows_gender(g, kinds)], ["FEMALE", "MALE", "NON_BINARY", None])
        self.app.set_content(self.admin, "gay_man")
        self.assertFalse(self.app.shows_gender("FEMALE", self.app.shown_kinds(self.admin)))

    def test_saved_search_skips_hidden_kinds(self):
        self.app.set_content(self.admin, "gay_man")
        self.app.stash.listed = [dict(cast(SCENE, "FEMALE", "MALE"), updated="2026-11-07T10:00:00Z"),
                                 dict(cast(OTHER, "MALE", "MALE"), updated="2026-11-06T10:00:00Z")]
        w = self.app.save_watch(self.admin, {"name": "Mine", "query": f"tags={TAG}", "since": "2026-11-01"})
        self.app.check_watch(w["id"])
        self.assertEqual([r["scene_id"] for r in self.app.db.all("SELECT * FROM requests")], [OTHER])
        self.app.set_content(self.admin, "everything")                      # the skipped one is still noted
        self.app.check_watch(w["id"])
        self.assertEqual(len(self.app.db.all("SELECT * FROM requests")), 2)


class JellyfinLinks(Base):
    def setUp(self):
        super().setUp()
        jf = self.app.jellyfin
        self.calls = []

        def call(path, timeout=20):
            self.calls.append(path)
            if path.startswith("System"):
                return {"Id": "srv1"}
            return {"Items": [{"Id": "jf1", "Path": "/mnt/storage/XXX/HD/a/a.mp4"},
                              {"Id": "jf2", "Path": "/media/elsewhere/b.mp4"}]}
        jf.call = call
        self.app.db.set_settings({"jellyfin_key": "KEY"})

    def test_found_by_path_or_file_name(self):
        self.assertEqual(self.app.jellyfin.find("/mnt/storage/XXX/HD/a/a.mp4"), "jf1")
        self.assertEqual(self.app.jellyfin.find("/mnt/storage/XXX/SD/b/b.mp4"), "jf2")
        self.assertEqual(len(self.calls), 2)   # one refresh: info and items

    def test_available_scenes_carry_it(self):
        self.app.request_scene(self.admin, SCENE)
        self.make_available(SCENE)
        self.assertEqual(self.app.state(SCENE)["jellyfin_id"], "jf1")

    def test_a_miss_refreshes_at_most_once_a_minute(self):
        self.app.jellyfin.find("/x/a.mp4")
        self.app.jellyfin.find("/x/c.mp4")
        self.assertEqual(len(self.calls), 2)

    def test_without_a_key_nothing_is_asked(self):
        self.app.db.set_settings({"jellyfin_key": ""})
        self.assertIsNone(self.app.jellyfin.find("/mnt/storage/XXX/HD/a/a.mp4"))
        self.assertEqual(self.calls, [])

    def test_init_sets_the_key_and_follows_a_new_one(self):
        self.app.db.set_settings({"jellyfin_key": ""})
        self.assertIn("Jellyfin key: set (available scenes get a Watch button)", d.init(self.app, jellyfin_key="K1"))
        self.assertIn("Jellyfin key: up to date", d.init(self.app, jellyfin_key="K1"))
        d.init(self.app, jellyfin_key="K2")
        self.assertEqual(self.app.db.setting("jellyfin_key"), "K2")
        self.app.db.set_settings({"jellyfin_key": "MINE"})       # set in Settings by hand
        self.assertIn("Jellyfin key: keeps the one set in Desireerr", d.init(self.app, jellyfin_key="K3"))
        self.assertEqual(self.app.db.setting("jellyfin_key"), "MINE")

    def test_init_sets_the_watch_addresses_unless_changed_in_settings(self):
        framed = "https://box/open/jellyfin?at={path}"
        self.assertIn("Watch button addresses: set",
                      d.init(self.app, jellyfin_link="https://box:18096/", jellyfin_link_framed=framed))
        self.assertEqual((self.app.db.setting("jellyfin_link"), self.app.db.setting("jellyfin_link_framed")),
                         ("https://box:18096", framed))
        self.assertIn("Watch button addresses: up to date",
                      d.init(self.app, jellyfin_link="https://box:18096", jellyfin_link_framed=framed))
        d.init(self.app, jellyfin_link="https://box2:18096", jellyfin_link_framed=framed)  # ours: follows
        self.assertEqual(self.app.db.setting("jellyfin_link"), "https://box2:18096")
        self.app.save_settings({"jellyfin_link": "https://mine:8920"})  # set in Settings by hand
        self.assertIn("Watch button addresses: keeps the ones set in Desireerr",
                      d.init(self.app, jellyfin_link="https://box3:18096", jellyfin_link_framed=framed))
        self.assertEqual(self.app.db.setting("jellyfin_link"), "https://mine:8920")
        with self.assertRaises(d.ApiError):
            d.init(self.app, jellyfin_link_framed="box/open?at={path}")


class SettingsChecks(Base):
    def test_addresses_and_topics_are_checked(self):
        self.app.whisparr.routes[("GET", "qualityprofile")] = []
        for body in ({"app_url": "javascript:alert(1)"}, {"notify_server": "ntfy.sh"},
                     {"notify_topic": "has spaces"}, {"jellyfin_link": "http://a b"}):
            with self.assertRaises(d.ApiError, msg=body):
                self.app.save_settings(body)
        out = self.app.save_settings({"app_url": "https://x.example/", "notify_events": ["available", "nope"],
                                      "notify_discreet": False, "stall_days": "500"})
        self.assertEqual((out["app_url"], out["notify_events"], out["notify_discreet"], out["stall_days"]),
                         ("https://x.example", ["available"], False, 365))

    def test_watch_addresses(self):
        self.app.whisparr.routes[("GET", "qualityprofile")] = []
        out = self.app.save_settings({"jellyfin_link": "https://jf.example:8920/", "jellyfin_new_tab": False,
                                      "jellyfin_link_framed": " https://box.example/open/jellyfin?at={path} "})
        self.assertEqual((out["jellyfin_link"], out["jellyfin_link_framed"], out["jellyfin_new_tab"]),
                         ("https://jf.example:8920", "https://box.example/open/jellyfin?at={path}", False))
        self.assertEqual(self.app.save_settings({"jellyfin_link": "https://box.example/#/go?to={path}"})
                         ["jellyfin_link"], "https://box.example/#/go?to={path}")
        for bad in ("https://box.example?at=x", "https://{path}", "javascript:{path}",
                    "https://box.example/?at={path} x", "box.example/?at={path}"):
            with self.assertRaises(d.ApiError, msg=bad):
                self.app.save_settings({"jellyfin_link_framed": bad})

    def test_old_databases_get_the_new_columns(self):
        path = Path(self.tmp.name) / "old.db"
        import sqlite3
        conn = sqlite3.connect(path)
        conn.executescript(d.SCHEMA.split("CREATE TABLE IF NOT EXISTS watches")[0])
        conn.close()
        cols = {r["name"] for r in d.DB(path).all("PRAGMA table_info(requests)")}
        self.assertTrue({"via", "watch_id", "notified", "searched_at"} <= cols)


class FavouriteTags(Base):
    def setUp(self):
        super().setUp()
        self.app.stash.tags = {SCENE: [TAG], OTHER: [TAG2]}
        self.app.stash.listed = [card(SCENE, "2026-11-07T10:00:00Z"), card(OTHER, "2026-11-06T10:00:00Z")]

    def test_per_user_with_stashdb_names(self):
        self.assertEqual(self.app.set_tag_feeling(self.user, TAG, "like"),
                         [{"id": TAG, "name": "Tag 1", "feeling": "like"}])
        self.app.set_tag_feeling(self.user, TAG, "like")     # twice is fine
        self.assertEqual(self.app.fav_tags(self.user), [{"id": TAG, "name": "Tag 1"}])
        self.assertEqual(self.app.fav_tags(self.admin), [])
        self.assertEqual(self.app.set_tag_feeling(self.user, TAG, "neutral"), [])
        with self.assertRaises(d.ApiError):
            self.app.set_tag_feeling(self.user, "bbbbbbbb-0000-0000-0000-000000000000", "like")

    def test_plan(self):
        favs = [TAG, TAG2]
        plan = self.app.tag_plan
        self.assertEqual(plan({"fav_tags": "1"}, favs), ({"value": favs, "modifier": "INCLUDES"}, [], [], []))
        # Favourites go to StashDB; the picked tags are checked here.
        self.assertEqual(plan({"fav_tags": "1", "tags": SCENE, "not_tags": OTHER}, favs),
                         ({"value": favs, "modifier": "INCLUDES"}, [], [SCENE], [OTHER]))
        self.assertEqual(plan({"fav_tags": "1", "tags": SCENE, "tag_mode": "any"}, favs)[1:3], ([SCENE], []))
        # One favourite and all picked tags: one exact criterion.
        self.assertEqual(plan({"fav_tags": "1", "tags": SCENE}, [TAG]),
                         ({"value": [SCENE, TAG], "modifier": "INCLUDES_ALL"}, [], [], []))
        self.assertEqual(plan({"tags": SCENE}, favs)[0]["value"], [SCENE])   # not asked for

    def test_browse_with_favourite_tags(self):
        self.assertEqual(self.app.browse_scenes({"fav_tags": "1"}, self.user)["scenes"], [])   # none yet
        self.assertEqual(self.app.stash.queries, [])
        self.app.set_tag_feeling(self.user, TAG, "like")
        self.app.browse_scenes({"fav_tags": "1"}, self.user)
        asked = [q for q in self.app.stash.queries if "tags" in q]  # (a scale measured too, for the chips)
        self.assertEqual(asked[-1]["tags"], {"value": [TAG], "modifier": "INCLUDES"})
        self.app.set_tag_feeling(self.user, TAG2, "like")
        out = self.app.browse_scenes({"fav_tags": "1", "tags": TAG}, self.user)
        asked = [q for q in self.app.stash.queries if "tags" in q]
        self.assertEqual(asked[-1]["tags"], {"value": [TAG, TAG2], "modifier": "INCLUDES"})
        self.assertEqual([x["id"] for x in out["scenes"]], [SCENE])        # OTHER lacks the picked TAG

    def test_saved_search_follows_the_favourites(self):
        w = self.app.save_watch(self.admin, {"name": "Favs", "query": "fav_tags=1", "since": "2026-11-01"})
        self.assertEqual(self.app.check_watch(w["id"])["found"], 0)          # no favourites yet
        self.app.set_tag_feeling(self.admin, TAG, "like")
        self.app.stash.listed = self.app.stash.listed[:1]   # what StashDB answers for TAG
        self.assertEqual(self.app.check_watch(w["id"])["requested"], 1)
        self.assertEqual(self.app.stash.queries[-1]["tags"], {"value": [TAG], "modifier": "INCLUDES"})
        self.app.db.run("UPDATE watches SET cursor = 'x'")
        self.app.set_tag_feeling(self.admin, TAG2, "like")                         # looks again
        self.assertEqual(self.app.db.one("SELECT cursor FROM watches")["cursor"], "")


class Taste(Base):
    """Every scene's taste points, a performer's scenes sorted by them, and the preference."""

    def setUp(self):
        super().setUp()
        self.app.stash.find_tag = lambda tid: {"id": tid, "name": f"Tag {tid}"}
        for tag, feeling in (("love", "love"), ("like", "like"), ("meh", "dislike"), ("no", "hate")):
            self.app.set_tag_feeling(self.user, tag, feeling)
        self.app.rare = {"like": 2.0}
        tags = {"s1": ["like"], "s2": ["love", "meh"], "s3": ["love", "no"], "s4": [], "s5": ["love"]}
        # StashDB's cards carry their tags
        self.app.stash.listed = [dict(scene(sid), tags=[{"id": t} for t in ts]) for sid, ts in tags.items()]

    def test_on_every_card(self):
        got = self.app.browse_scenes({}, self.user)["scenes"]
        self.assertEqual([(x["id"], x.get("taste")) for x in got],
                         [("s1", 4), ("s2", -1), ("s3", None), ("s4", 0), ("s5", 4)])
        self.assertEqual([x["hated"] for x in got], [False, False, True, False, False])
        self.assertNotIn("tags", got[0])                                   # not sent
        self.assertIn("tags", self.app.stash.listed[0])                    # StashDB's cached card stays
        self.assertNotIn("taste", self.app.browse_scenes({}, self.admin)["scenes"][0])  # no feelings

    def test_cutoffs_are_measured_with_floors(self):
        self.assertEqual(d.taste_cutoffs([30] * 10), d.SCALE_FLOORS)            # too small a sample
        scores = list(range(-10, 90))                                              # 100 of them: -10..89
        cut = d.taste_cutoffs(scores)
        self.assertEqual(cut, {"cold": -8, "cool": -1, "warm": 80, "hot": 88})   # 2%, 90%, 98%; 10% is 0: the floor
        flat = d.taste_cutoffs([0] * 99 + [3])                                     # nearly all the same
        self.assertEqual(flat, d.SCALE_FLOORS)
        self.assertLess(flat["cold"], flat["cool"])
        self.assertLess(flat["warm"], flat["hot"])

    def test_tiers(self):
        cut = {"cold": -6, "cool": -1, "warm": 18, "hot": 27}
        tiers = [(None, "hated"), (-9, "cold"), (-6, "cold"), (-2, "cool"), (-1, "cool"), (0, "zero"), (5, "mid"),
                 (17, "mid"), (18, "warm"), (26, "warm"), (27, "hot"), (70, "hot")]
        for score, tier in tiers:
            self.assertEqual(d.taste_tier(score, cut), tier, score)

    def test_flame(self):
        feel = {"love": 2, "like": 1, "meh": -1, "no": -2}
        perf = {"loved": (8, "love"), "liked": (4, "like"), "followed": (4, "followed"),
                "asked": (1.2, "requested"), "disliked": (-4, "dislike"), "hated": (None, "hate")}
        flame = lambda tags, people: d.flame_level(tags, people, feel, perf)  # noqa: E731
        self.assertEqual(flame(["love"], ["loved"]), "hi")
        self.assertEqual(flame(["love", "like"], ["loved", "liked"]), "hi")
        self.assertEqual(flame(["love"], ["liked"]), "lo")
        self.assertEqual(flame(["love"], ["followed"]), "lo")
        self.assertIsNone(flame(["love"], ["asked"]))                  # asked for, not wanted enough
        self.assertIsNone(flame(["like"], ["loved"]))                  # needs a loved tag
        self.assertIsNone(flame(["love", "meh"], ["loved"]))           # nothing disliked
        self.assertIsNone(flame(["love", "no"], ["loved"]))
        self.assertIsNone(flame(["love"], ["loved", "disliked"]))
        self.assertIsNone(flame(["love"], ["loved", "hated"]))
        self.assertIsNone(flame(["love"], []))

    def test_cards_are_plain_until_the_scale_is_measured(self):
        got = {x["id"]: x for x in self.app.browse_scenes({}, self.user)["scenes"]}
        self.assertEqual([x["taste_tier"] for x in got.values()], [None, None, "hated", None, None])  # plain
        self.assertEqual(got["s1"]["taste"], 4)                      # the points are there at once
        self.app.measure_scale(self.user)
        got = {x["id"]: x for x in self.app.browse_scenes({}, self.user)["scenes"]}
        self.assertEqual(got["s1"]["taste_tier"], "warm")            # 4: the floors, this tiny feed being
        self.assertEqual(got["s3"]["taste_tier"], "hated")           # a thin sample
        self.assertEqual(got["s2"]["taste_tier"], "cool")
        self.assertIsNone(got["s1"]["taste_fire"])

    def test_scale_is_measured_in_the_background(self):
        self.app.background_scales = True
        self.app.stash.queries.clear()
        self.assertIsNone(self.app.taste_scale(self.user))           # asked: nothing yet, no waiting
        self.app.scale_threads[self.user["id"]].join(10)
        cut = self.app.taste_scale(self.user)
        self.assertEqual(cut, d.taste_cutoffs(self.app.sample_scores(self.user)))
        asked = len(self.app.stash.queries)
        self.assertEqual(self.app.taste_scale(self.user), cut)
        self.assertEqual(len(self.app.stash.queries), asked)         # kept, nothing asked again

    def test_old_steps_serve_while_new_ones_are_measured(self):
        self.app.measure_scale(self.user)
        old = self.app.taste_scale(self.user)
        self.assertIsNotNone(old)
        self.app.set_tag_feeling(self.user, "like", "love")          # feelings changed
        self.assertEqual(self.app.taste_scale(self.user), old)       # the old ones serve meanwhile
        self.assertLessEqual(self.app.scales[self.user["id"]]["until"], d.now())   # but are due
        self.assertEqual(self.app.taste_scale(None), None)

    def test_a_measure_that_saw_old_feelings_is_not_kept(self):
        real = self.app.sample_scores
        def sample(user):
            scores = real(user)
            self.app.set_tag_feeling(self.user, "like", "love")      # changed while it was measuring
            return scores
        self.app.sample_scores = sample
        self.app.measure_scale(self.user)
        self.assertLessEqual(self.app.scales[self.user["id"]]["until"], d.now())

    def test_a_failed_measure_keeps_what_there_is(self):
        self.app.measure_scale(self.user)
        old = self.app.scales[self.user["id"]]["cut"]
        self.app.scales[self.user["id"]]["until"] = 0
        self.app.sample_scores = lambda user: (_ for _ in ()).throw(d.ApiError(502, "StashDB is down"))
        self.app.measure_scale(self.user)
        self.assertEqual(self.app.taste_scale(self.user), old)
        self.assertGreater(self.app.scales[self.user["id"]]["until"], d.now())      # tried again later

    def test_sorted_by_taste(self):
        out = self.app.browse_scenes({"sort": "TASTE", "performers": "aaaaaaaa-1", "per_page": "2"}, self.user)
        self.assertEqual([x["id"] for x in out["scenes"]], ["s1", "s5"])   # 4 and 4: the newest first
        self.assertEqual((out["count"], out["newest"]), (5, False))
        q = [q for q in self.app.stash.queries if "performers" in q][-1]
        self.assertEqual((q["sort"], q["per_page"], q["performers"]["value"]), ("DATE", 100, ["aaaaaaaa-1"]))
        out = self.app.browse_scenes({"sort": "TASTE", "page": "3", "per_page": "2"}, self.user)
        self.assertEqual([x["id"] for x in out["scenes"]], ["s3"])         # the hated one last

    def test_newest_pool(self):
        self.app.stash.listed = [scene(f"{n:08d}-x") for n in range(d.TASTE_POOL + 50)]
        out = self.app.browse_scenes({"sort": "TASTE"}, self.user)
        self.assertEqual((out["count"], out["newest"]), (d.TASTE_POOL, d.TASTE_POOL))

    def test_scene_page(self):
        sc = dict(scene("s2"), tags=[{"id": "love", "name": "Loved"}, {"id": "meh", "name": "Meh"},
                                     {"id": "x", "name": "Other"}])
        self.app.stash.scenes["s2"] = sc
        got = self.app.scene("s2", self.user)
        self.assertEqual(got["taste"], -1)
        self.assertEqual(got["taste_parts"], [
            {"kind": "tag", "id": "meh", "name": "Meh", "feeling": "dislike", "points": -5},
            {"kind": "tag", "id": "love", "name": "Loved", "feeling": "love", "points": 4}])
        self.assertNotIn("taste", self.app.scene("s2", self.admin))
        self.app.stash.find_performer = lambda pid: {"id": pid, "name": "Ann"}
        self.app.stash.set_favorite = lambda *a: None
        self.app.set_performer_feeling(self.admin, "p1", "like")
        sc["performers"] = [{"as": None, "performer": {"id": "p1", "name": "Ann"}}]
        self.assertNotIn("taste", self.app.scene("s2", self.user)["taste_parts"][0])
        self.assertEqual(self.app.scene("s2", self.user)["taste"], -1)    # the admin's, not theirs
        got = self.app.scene("s2", self.admin)
        self.assertEqual(got["taste"], 4)
        self.assertEqual(got["taste_parts"], [{"kind": "performer", "id": "p1", "name": "Ann", "why": "like", "points": 4}])

    def people(self, *ids, tags=()):
        return {"id": "c", "performers": [{"as": None, "performer": {"id": i}} for i in ids],
                "tags": [{"id": t} for t in tags]}

    def test_performers(self):
        app = self.app
        app.stash.favourites = ["fav"]                                  # StashDB's: not read
        app.stash.find_performer = lambda pid: {"id": pid, "name": pid.upper()}
        for pid, feeling in (("aaaaaaaa-love", "love"), ("aaaaaaaa-like", "like"),
                             ("aaaaaaaa-meh", "dislike"), ("aaaaaaaa-no", "hate")):
            app.set_performer_feeling(self.user, pid, feeling)
        perf = app.performer_taste(self.user)
        self.assertNotIn("fav", perf)
        self.assertEqual([perf[p] for p in ("aaaaaaaa-love", "aaaaaaaa-like", "aaaaaaaa-meh", "aaaaaaaa-no")],
                         [(8, "love"), (4, "like"), (-4, "dislike"), (None, "hate")])
        points = lambda *ids, tags=(): d.performer_points(ids, tags, perf)
        self.assertEqual(points("aaaaaaaa-like", "aaaaaaaa-meh", "x"), 0)
        self.assertEqual(points("aaaaaaaa-like", "aaaaaaaa-love"), 12)              # together: add up
        several = [next(iter(d.MULTI_SCENE_TAGS))]
        self.assertEqual(points("aaaaaaaa-like", "aaaaaaaa-love", "aaaaaaaa-meh", tags=several), 4)  # best, worst
        self.assertIsNone(points("aaaaaaaa-like", "aaaaaaaa-no"))                   # hated: never
        self.assertIsNone(d.taste((5, 0, 0, False), points("aaaaaaaa-no")))
        self.assertEqual(app.performer("aaaaaaaa-meh", self.user)["feeling"], "dislike")
        self.assertEqual(app.favourite_performers(self.user), {"aaaaaaaa-love", "aaaaaaaa-like"})
        app.set_performer_feeling(self.user, "aaaaaaaa-like", "neutral")
        self.assertNotIn("aaaaaaaa-like", app.performer_taste(self.user))
        self.assertEqual([x["feeling"] for x in app.performer_feelings(self.user, named=True)],
                         ["love", "dislike", "hate"])                               # by name

    def test_admins_feelings_make_stashdb_favourites(self):
        app, synced = self.app, []
        app.stash.find_performer = lambda pid: {"id": pid, "name": pid}
        app.stash.set_favorite = lambda kind, pid, fav: synced.append((kind, pid, fav))
        app.set_performer_feeling(self.user, "aaaaaaaa-1", "love")
        self.assertEqual(synced, [])                                    # not an admin: theirs only
        app.set_performer_feeling(self.admin, "aaaaaaaa-1", "love")
        app.set_performer_feeling(self.admin, "aaaaaaaa-1", "dislike")
        self.assertEqual(synced, [("performer", "aaaaaaaa-1", True), ("performer", "aaaaaaaa-1", False)])
        other = self.user_row(app.create_user("boss2", "password1", is_admin=True))
        app.set_performer_feeling(other, "aaaaaaaa-1", "like")
        app.set_performer_feeling(self.admin, "aaaaaaaa-1", "hate")
        self.assertEqual(synced[-1], ("performer", "aaaaaaaa-1", True))  # the other admin likes them

        def down(*a):
            raise d.ApiError(502, "StashDB is down")
        app.stash.set_favorite = down
        self.assertEqual(app.set_performer_feeling(self.admin, "aaaaaaaa-2", "like"),
                         {"feeling": "like", "stashdb": "StashDB is down"})
        self.assertEqual(app.performer_feelings(self.admin)["aaaaaaaa-2"], 1)  # kept all the same

    def test_stashdb_favourites_imported_once(self):
        app = self.app
        app.stash.query_performers = lambda inp: {"count": 2, "performers": [
            {"id": "aaaaaaaa-1", "name": "Ann"}, {"id": "aaaaaaaa-2", "name": "Bea"}]}
        app.stash.find_performer = lambda pid: {"id": pid, "name": pid}
        app.stash.set_favorite = lambda *a: None
        app.set_performer_feeling(self.admin, "aaaaaaaa-2", "love")
        self.assertEqual(app.import_stash_favourites(), 2)
        self.assertEqual(app.performer_feelings(self.admin), {"aaaaaaaa-1": 1, "aaaaaaaa-2": 2})  # kept
        self.assertEqual(app.performer_feelings(self.user), {})
        self.assertEqual(app.import_stash_favourites(), 0)                # once
        favs, synced = {"aaaaaaaa-1", "aaaaaaaa-3"}, []
        app.stash.query_performers = lambda inp: {"count": len(favs), "performers": [{"id": i} for i in sorted(favs)]}
        app.stash.set_favorite = lambda kind, pid, fav: synced.append((pid, fav))
        app.set_performer_feeling(self.user, "aaaaaaaa-4", "love")       # not an admin's: not theirs
        self.assertEqual(app.sync_stash_favourites(), 2)
        self.assertEqual(synced, [("aaaaaaaa-2", True), ("aaaaaaaa-3", False)])
        self.assertEqual(app.sync_stash_favourites(), 0)                  # once

    def test_browse_performers_filters(self):
        app, seen = self.app, []
        app.stash.query_performers = lambda inp: seen.append(inp) or {"count": 0, "performers": []}
        app.browse_performers({"country": "HU", "ethnicity": "CAUCASIAN", "born_from": "1987", "born_to": "1989"})
        self.assertEqual(seen[-1]["country"], {"value": "HU", "modifier": "EQUALS"})
        self.assertEqual(seen[-1]["ethnicity"], "CAUCASIAN")
        self.assertEqual(seen[-1]["birthdate"], {"value": "1986-12-31", "modifier": "GREATER_THAN"})
        self.assertEqual(seen[-1]["birth_year"], {"value": 1990, "modifier": "LESS_THAN"})
        app.browse_performers({"born_from": "1989", "born_to": "1987"})      # either way round
        self.assertEqual((seen[-1]["birthdate"]["value"], seen[-1]["birth_year"]["value"]), ("1986-12-31", 1990))
        app.browse_performers({"born_to": "1990"})                             # one end only
        self.assertNotIn("birthdate", seen[-1])
        self.assertEqual(seen[-1]["birth_year"]["value"], 1991)
        app.browse_performers({"country": "Hungary", "ethnicity": "ELF", "born_from": "19x"})
        self.assertFalse({"country", "ethnicity", "birthdate", "birth_year"} & set(seen[-1]))

    def test_hated_performer_never_recommended(self):
        app = self.app
        app.stash.find_performer = lambda pid: {"id": pid, "name": pid}
        app.set_performer_feeling(self.user, "aaaaaaaa-no", "hate")
        app.stash.listed[0]["performers"] = [{"as": None, "performer": {"id": "aaaaaaaa-no"}}]
        got = {x["id"]: x for x in app.browse_scenes({}, self.user)["scenes"]}
        self.assertTrue(got["s1"]["hated"])
        self.assertNotIn("s1", [x["id"] for x in app.by_feelings(app.stash.listed, self.user)])

    def test_learned_from_requests(self):
        app, day = self.app, 86400
        cards = {"r1": self.people("ann", "bob"), "r2": self.people("ann"), "r3": self.people("ann"),
                 "r4": self.people("cid", tags=d.MULTI_SCENE_TAGS), "r5": self.people("dee"), "r6": self.people("eve")}
        for sid, c in cards.items():
            c["id"] = sid
        app.stash.find_scenes = lambda ids: [cards[i] for i in ids if i in cards]
        now = 1000 * day
        for sid, age, extra in (("r1", 0, {}), ("r2", 0, {}), ("r3", 0, {}), ("r4", 0, {}),
                                ("r5", 365, {}), ("r6", 0, {"status": "declined"})):
            app.db.run("INSERT INTO requests(scene_id, user_id, status, created) VALUES (?, ?, ?, ?)",
                       (sid, self.user["id"], extra.get("status", "approved"), now - age * day))
        app.db.run("INSERT INTO requests(scene_id, user_id, status, created, via) VALUES ('r2', ?, 'approved', ?, 'w')",
                   (self.user["id"], now))   # a saved search's: not counted
        got = {p: round(a, 2) for p, a in app.learned_performers(self.user, at=now).items()}
        # ann: three of hers 0.65; bob one 0.29; dee one, a year ago (half) 0.16; cid: a compilation;
        # eve: declined
        self.assertEqual(got, {"ann": 0.65, "bob": 0.29, "dee": 0.16})

    def test_preference(self):
        server = d.Server(("127.0.0.1", 0), d.Handler, self.app)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        token = self.app.new_session(self.user["id"])

        def post(body):
            conn = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=5)
            conn.request("POST", "/api/prefs", json.dumps(body), {
                "Content-Type": "application/json", "X-Requested-With": "desireerr",
                "Cookie": f"{d.SESSION_COOKIE}={token}"})
            resp = conn.getresponse()
            resp.read()
            conn.close()
            return resp.status
        self.assertEqual(self.app.session_user(token)["performer_sort"], "TASTE")   # to start with
        self.assertEqual(post({"performer_sort": "DATE"}), 200)
        self.assertEqual(self.app.session_user(token)["performer_sort"], "DATE")
        self.assertEqual(post({"performer_sort": "TITLE"}), 400)


def profile(pid, **kw):
    return dict({"id": pid, "name": pid, "gender": "FEMALE", "images": [], "scene_count": 10}, **kw)


class SimilarPerformers(Base):
    ABBIE = dict(country="HU", hair_color="BLACK", career_start_year=2008, birth_date="1989-05-19",
                 ethnicity="CAUCASIAN", height=170, cup_size="D", breast_type="FAKE", eye_color="BROWN")

    def setUp(self):
        super().setUp()
        self.profiles = {
            "abbie": profile("abbie", **self.ABBIE),
            "twin": profile("twin", **dict(self.ABBIE, hair_color="BRUNETTE", career_start_year=2009)),
            "later": profile("later", **dict(self.ABBIE, career_start_year=2020, birth_date="2001-01-01")),
            "blonde": profile("blonde", **dict(self.ABBIE, hair_color="BLONDE", career_start_year=2010)),
            "costar": profile("costar", country="CZ", hair_color="BROWN", career_start_year=2008, ethnicity="CAUCASIAN"),
            "sparse": profile("sparse", country="HU"),
        }
        self.asked = []

        def performer_profiles(inp, ttl=3600):
            self.asked.append(inp)
            if inp.get("performed_with"):
                return [self.profiles["costar"]] if inp["page"] == 1 else []
            return [p for k, p in self.profiles.items() if p.get("country") == "HU"] if inp["page"] == 1 else []
        self.app.stash.performer_profiles = performer_profiles
        self.app.stash.performer_profile = lambda pid, ttl=3600: self.profiles.get(pid)
        self.app.stash.query_scenes_many = lambda inputs, ttl=300: [[] for _ in inputs]

    def test_lookalike(self):
        abbie, P = self.profiles["abbie"], self.profiles
        score = {k: d.lookalike(abbie, p) for k, p in P.items()}
        self.assertAlmostEqual(score["abbie"], 100)
        self.assertGreater(score["twin"], 90)                          # black ~ brunette, a year apart
        self.assertGreater(score["twin"], score["blonde"])
        self.assertGreater(score["blonde"], score["later"])            # the era counts more than hair
        self.assertEqual(score["sparse"], 0)                           # too little to tell

    def test_on_a_performers_page(self):
        got = self.app.similar_performers("abbie", self.user)["performers"]
        self.assertEqual([p["id"] for p in got[:3]], ["twin", "blonde", "later"])
        self.assertNotIn("abbie", [p["id"] for p in got])
        self.assertIn("costar", [p["id"] for p in got])
        q = [a for a in self.asked if not a.get("performed_with")][0]
        self.assertEqual((q["country"], q["gender"], q["sort"]), ({"value": "HU", "modifier": "EQUALS"}, "FEMALE", "POPULARITY"))
        self.app.stash.find_performer = lambda pid: {"id": pid, "name": pid}
        self.app.set_performer_feeling(self.user, "twin", "hate")
        self.assertNotIn("twin", [p["id"] for p in self.app.similar_performers("abbie", self.user)["performers"]])

    def test_taste_nudges(self):
        self.app.performer_tastes = lambda ids, user, ttl=3600: {"later": 200}
        got = self.app.similar_performers("abbie", self.user)["performers"]
        self.assertEqual(got[0]["id"], "later")                         # +60 (200 * 0.3)
        self.assertEqual(got[0]["taste"], 200)

    def test_might_like(self):
        app = self.app
        self.assertEqual(app.might_like(self.user), [])                 # loves nobody yet
        app.stash.find_performer = lambda pid: {"id": pid, "name": pid}
        app.set_performer_feeling(self.user, "abbie", "love")
        app.set_performer_feeling(self.user, "blonde", "like")
        got = app.might_like(self.user)
        ids = [p["id"] for p in got]
        self.assertEqual(ids[0], "twin")
        self.assertNotIn("blonde", ids)                                 # has a feeling already
        self.assertEqual(got[0]["like"], "abbie")
        with unittest.mock.patch.object(d, "MIGHT_LIKE_EACH", 1):
            self.assertEqual([p["like"] for p in app.might_like(self.user)], ["abbie"])  # one each


def full_scene(sid=SCENE):
    return {**scene(sid), "details": "What happens & more", "duration": 3725, "director": "Dir",
            "tags": [{"id": "t1", "name": "Hotel"}, {"id": "t2", "name": "Interview"}],
            "performers": [
                {"as": None, "performer": {"id": "p1", "name": "Ann", "images": [
                    {"url": "https://stashdb.org/images/ann1"}, {"url": "https://stashdb.org/images/ann2"}]}},
                {"as": "Bob B.", "performer": {"id": "p2", "name": "Bob", "images": []}}]}


class Nfo(unittest.TestCase):
    """The downloaded scenes' .nfo files, written from StashDB in place of Whisparr's."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.kodi = {"id": 3, "implementation": "XbmcMetadata", "enable": True,
                     "fields": [{"name": "movieMetadata", "value": True}, {"name": "movieImages", "value": True}]}
        self.puts = []

        def put(body, params):
            self.puts.append(body["enable"])
            self.kodi = json.loads(json.dumps(body))
            return body
        self.app = make_app(self.tmp.name, {("GET", "metadata"): lambda b, p: [json.loads(json.dumps(self.kodi))],
                                            ("PUT", "metadata/3"): put})
        self.lib = Path(self.tmp.name) / "lib"
        self.video = self.lib / "Studio" / "2026-11-01 - A scene [x]" / "A.Scene.1080p.mp4"
        self.video.parent.mkdir(parents=True)
        self.video.write_bytes(b"")
        self.app.whisparr.index = {
            SCENE: {"id": 1, "has_file": True, "path": str(self.video), "item_type": "scene"},
            OTHER: {"id": 2, "has_file": False, "path": "", "item_type": "scene"}}
        self.asked = []

        def find_many(field, ids, selection, fragments="", ttl=300):
            self.asked.append(list(ids))
            return [full_scene(i) for i in ids if i == SCENE]
        self.app.stash.find_many = find_many
        self.fetched = []  # never StashDB's image server from a test
        self.app.fetch_image = lambda url: self.fetched.append(url) or (b"JPEG", "image/jpeg")

    def tearDown(self):
        self.tmp.cleanup()

    def test_the_nfo(self):
        text = d.scene_nfo(full_scene())
        self.assertIn("<!-- Desireerr wrote this from StashDB", text)
        root = d.ET.fromstring(text.split("\n", 2)[2])
        self.assertEqual(root.findtext("title"), "A scene")
        self.assertEqual(root.findtext("plot"), "What happens & more")
        self.assertEqual((root.findtext("premiered"), root.findtext("year")), ("2026-11-01", "2026"))
        self.assertEqual(root.findtext("runtime"), "62")
        self.assertEqual(root.findtext("studio"), "Studio")
        self.assertEqual([g.text for g in root.findall("genre")], ["Hotel", "Interview"])
        self.assertEqual(root.find("uniqueid").attrib, {"type": "stashdb", "default": "true"})
        self.assertIsNone(root.find("credits"))  # Jellyfin would list them as writers too
        actors = root.findall("actor")
        self.assertEqual([a.findtext("name") for a in actors], ["Ann", "Bob"])
        self.assertEqual(actors[0].findtext("thumb"), "https://stashdb.org/images/ann1?size=600")
        self.assertIsNone(actors[1].find("thumb"))
        self.assertEqual(actors[1].findtext("role"), "Bob B.")

    def test_written_once_and_whisparr_off(self):
        nfo = self.video.with_suffix(".nfo")
        nfo.write_text("<movie><title>Whisparr's</title><credits>Ann</credits></movie>")
        self.assertEqual(self.app.sync_nfos(), 1)
        self.assertIn("<thumb>https://stashdb.org/images/ann1?size=600</thumb>", nfo.read_text())
        self.assertEqual(self.puts, [False])
        self.assertEqual(self.app.db.setting("whisparr_nfo_off"), "1")
        self.assertEqual(self.asked, [[SCENE]])  # nothing for the scene without a file
        self.assertEqual(self.app.sync_nfos(), 0)  # ours already: StashDB isn't asked again
        self.assertEqual((self.asked, self.puts), ([[SCENE]], [False]))

    def test_an_upgrade_leaves_no_old_nfo(self):
        old = self.video.with_name("A.Scene.720p.nfo")
        old.write_text(d.scene_nfo(full_scene()))
        keep = self.video.with_name("notes.nfo")      # not ours: stays
        keep.write_text("<x/>")
        self.app.sync_nfos()
        self.assertTrue(self.video.with_suffix(".nfo").exists())
        self.assertFalse(old.exists())
        self.assertTrue(keep.exists())

    def test_a_scene_stashdb_lacks_waits(self):
        self.app.whisparr.index[OTHER] = {"id": 2, "has_file": True, "item_type": "scene",
                                          "path": str(self.video.with_name("Other.mp4"))}
        self.app.sync_nfos()
        self.app.sync_nfos()
        self.assertEqual([sorted(a) for a in self.asked], [sorted([SCENE, OTHER])])
        self.assertIn(OTHER, self.app.nfo_missing)

    def test_jellyfin_reads_it_again(self):
        self.app.db.set_settings({"jellyfin_key": "jk"})
        refreshed = []
        self.app.jellyfin.find = lambda path: "item1" if path == str(self.video) else None
        self.app.jellyfin.refresh_item = refreshed.append
        self.app.sync_nfos()
        self.assertEqual(refreshed, ["item1"])

    def test_off_gives_whisparr_its_nfo_back(self):
        self.app.sync_nfos()
        self.app.db.set_settings({"write_nfo": "0"})
        self.assertEqual(self.app.sync_nfos(), 0)
        self.assertEqual(self.puts, [False, True])
        self.assertEqual(self.app.db.setting("whisparr_nfo_off"), "0")
        self.app.sync_nfos()  # already back: no more changes
        self.assertEqual(self.puts, [False, True])

    def test_cover_is_folder_jpg(self):
        folder = self.video.parent
        (folder / "screenshot.jpg").write_bytes(b"SHOT")  # Whisparr's: a photo of its own in Jellyfin
        self.app.sync_nfos()
        self.assertEqual((folder / "folder.jpg").read_bytes(), b"SHOT")
        self.assertFalse((folder / "screenshot.jpg").exists())
        self.assertEqual(self.fetched, [])

    def test_cover_from_stashdb(self):
        self.app.sync_nfos()
        self.assertEqual((self.video.parent / "folder.jpg").read_bytes(), b"JPEG")
        self.assertEqual(self.fetched, ["https://cdn.stashdb.org/a?size=1280"])  # the landscape one

    def test_own_cover_and_done_scenes_stay(self):
        folder = self.video.parent
        (folder / "folder.png").write_bytes(b"MINE")
        self.app.sync_nfos()
        self.assertEqual((folder / "folder.png").read_bytes(), b"MINE")
        self.assertFalse((folder / "folder.jpg").exists())
        (folder / "screenshot.jpg").write_bytes(b"SHOT")  # Whisparr made one again: it goes
        self.asked.clear()
        self.app.sync_nfos()
        self.assertFalse((folder / "screenshot.jpg").exists())
        self.app.sync_nfos()
        self.assertEqual(len(self.asked), 1)

    def test_whisparr_back_on_with_both(self):
        self.kodi["fields"][0]["value"] = False  # .nfo off by hand, pictures on
        self.app.sync_nfos()
        self.app.db.set_settings({"write_nfo": "0"})
        self.app.sync_nfos()
        self.assertTrue(self.kodi["enable"])
        self.assertEqual([f["value"] for f in self.kodi["fields"]], [True, True])

    def test_left_alone_when_whisparr_writes_none(self):
        self.kodi["enable"] = False
        self.app.sync_nfos()
        self.assertEqual(self.puts, [])
        self.app.db.set_settings({"write_nfo": "0"})
        self.app.sync_nfos()
        self.assertEqual(self.puts, [])  # we didn't turn it off, so we don't turn it on


if __name__ == "__main__":
    unittest.main()
