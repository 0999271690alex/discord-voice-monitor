import ast
import json
import logging
import sqlite3
import sys
from pathlib import Path
from types import SimpleNamespace
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

ENGINE = {"_meta", "movie_dur", "movie_n", "version_cluster", "version_group", "watch_done", "watch_sync",
          "watch_handover", "VERSION_DUR_TOL"}
WANTED = {"meta_of", "version_group", "group_ids", "primary_id", "watch_latest", "watch_adopt", "pick_episode",
          "watchers", "seen_secs", "is_done"}


class Database:
    def __init__(self):
        self.c = sqlite3.connect(":memory:")
        self.c.row_factory = sqlite3.Row
        self.c.executescript(
            "CREATE TABLE kino_items (id INTEGER PRIMARY KEY, guild_id INTEGER, kind TEXT, tmdb_id INTEGER, "
            "state TEXT, meta TEXT);"
            "CREATE TABLE kino_watch (uid INTEGER, item_id INTEGER, n INTEGER, pos REAL, dur REAL, ts INTEGER, "
            "seen TEXT, PRIMARY KEY(uid, item_id, n));"
            "CREATE TABLE kino_rate (item_id INTEGER, n INTEGER, uid INTEGER, score INTEGER, ts INTEGER, PRIMARY KEY(item_id, n, uid));")

    def q(self, sql, params=()):
        return self.c.execute(sql, params).fetchall()

    def x(self, sql, params=()):
        self.c.execute(sql, params)

    def film(self, iid, dur, guild=1, kind="movie", tmdb=7, state="ready", files=1):
        meta = {"files": [{"n": i, "duration": dur} for i in range(files)]} if dur is not None else {"files": []}
        self.c.execute("INSERT INTO kino_items VALUES (?,?,?,?,?,?)", (iid, guild, kind, tmdb, state, json.dumps(meta)))

    def watch(self, uid, iid, n, pos, dur, ts, seen=None):
        self.c.execute("INSERT INTO kino_watch VALUES (?,?,?,?,?,?,?)", (uid, iid, n, pos, dur, ts, seen))


def _exec(path, names, ns):
    tree = ast.parse((ROOT / path).read_text(encoding="utf-8"))
    nodes = [n for n in tree.body if (isinstance(n, ast.FunctionDef) and n.name in names)
             or (isinstance(n, ast.Assign) and getattr(n.targets[0], "id", "") in names | {"SEEN_STEP"})]
    exec(compile(ast.fix_missing_locations(ast.Module(body=nodes, type_ignores=[])), path, "exec"), ns)
    return ns


def load(db):
    eng = _exec("kino_engine.py", ENGINE, {"json": json})
    ns = {"json": json, "core": SimpleNamespace(db=db, log=logging.getLogger("t")),
          "kino_engine": SimpleNamespace(**eng), "movie_dur": eng["movie_dur"], "movie_n": eng["movie_n"],
          "version_cluster": eng["version_cluster"]}
    _exec("kinoweb.py", WANTED, ns)
    ns["eng"] = SimpleNamespace(**eng)
    return SimpleNamespace(**ns)


def row(db, iid):
    return db.q("SELECT * FROM kino_items WHERE id=?", (iid,))[0]


class VersionGroupTests(unittest.TestCase):
    def setUp(self):
        self.db = Database()
        self.k = load(self.db)

    def ids(self, iid):
        return [r["id"] for r in self.k.version_group(row(self.db, iid))]

    def test_same_duration_within_two_seconds_is_one_group_primary_is_min_id(self):
        self.db.film(18, 7200)
        self.db.film(12, 7202)          # рівно 2 с — ще в групі
        self.assertEqual(self.ids(18), [12, 18])
        self.assertEqual(self.ids(12), [12, 18])
        self.assertEqual(self.k.primary_id(18, 0), 12)
        self.assertEqual(self.k.primary_id(12, 0), 12)

    def test_duration_outside_tolerance_stays_separate(self):
        self.db.film(1, 7200)
        self.db.film(2, 7203)           # 3 с — інший монтаж
        self.db.film(3, 8100)           # режисерська
        self.assertEqual(self.ids(1), [1])
        self.assertEqual(self.ids(2), [2])
        self.assertEqual(self.k.primary_id(3, 0), 3)

    def test_chain_gives_same_primary_for_every_member(self):
        self.db.film(5, 7200)
        self.db.film(3, 7201.5)
        self.db.film(9, 7203)
        for i in (3, 5, 9):
            self.assertEqual(self.k.primary_id(i, 0), 3)

    def test_other_tmdb_guild_kind_state_do_not_mix(self):
        self.db.film(1, 7200)
        self.db.film(2, 7200, tmdb=8)
        self.db.film(3, 7200, guild=2)
        self.db.film(4, 7200, kind="series")
        self.db.film(5, 7200, state="processing")
        self.db.film(6, 7200, state="removed")
        self.assertEqual(self.ids(1), [1])
        self.assertEqual(self.ids(4), [4])
        self.assertEqual(self.ids(5), [5])

    def test_missing_duration_or_tmdb_or_multi_file_does_not_group_and_does_not_fail(self):
        self.db.film(1, 7200)
        self.db.film(2, None)
        self.db.film(3, 7200, files=2)
        self.db.film(4, 7200, tmdb=None)
        self.assertEqual(self.ids(1), [1])
        self.assertEqual(self.ids(2), [2])
        self.assertEqual(self.ids(3), [3])
        self.assertEqual(self.ids(4), [4])
        self.assertEqual(self.k.group_ids(999), [999])          # нема такого запису

    def test_primary_only_for_the_single_file_of_a_movie(self):
        self.db.film(1, 7200)
        self.db.film(2, 7200)
        self.assertEqual(self.k.primary_id(2, 0), 1)
        self.assertEqual(self.k.primary_id(2, 1), 2)        # чужий номер файлу — не кімната фільму
        self.assertEqual(self.k.primary_id(999, 0), 999)    # нема запису

    def test_series_keeps_own_room_key(self):
        self.db.film(30, 2400, kind="series", tmdb=9)
        self.db.film(31, 2400, kind="series", tmdb=9)
        self.assertEqual(self.k.primary_id(31, 0), 31)

    def test_different_file_number_is_not_grouped(self):
        self.db.film(1, 7200)
        self.db.film(2, 7200)
        self.db.c.execute("UPDATE kino_items SET meta=? WHERE id=2", (json.dumps({"files": [{"n": 1, "duration": 7200}]}),))
        self.assertEqual(self.ids(1), [1])


class ProgressTests(unittest.TestCase):
    def setUp(self):
        self.db = Database()
        self.k = load(self.db)
        self.db.film(12, 7200)
        self.db.film(18, 7201)

    def test_latest_row_from_group_is_read(self):
        self.db.watch(1, 18, 1, 600, 7200, 100)           # старий запис під не-primary
        self.db.watch(1, 12, 1, 300, 7200, 50)
        self.assertEqual(self.k.watch_latest(1, 12, 1)["pos"], 600)
        self.assertEqual(self.k.watch_latest(1, 18, 1)["pos"], 600)
        self.assertIsNone(self.k.watch_latest(2, 18, 1))

    def test_pick_episode_resumes_from_group_row(self):
        self.db.watch(1, 18, 1, 600, 7200, 100)
        files = [{"n": 1, "duration": 7200}]
        _, f, resume = self.k.pick_episode(1, 12, files, None)
        self.assertEqual(resume, 600)
        _, f, resume = self.k.pick_episode(1, 18, files, 1)
        self.assertEqual(resume, 600)

    def test_pick_episode_done_in_group_is_not_resumed(self):
        self.db.watch(1, 18, 1, 7100, 7200, 100)          # додивлено
        files = [{"n": 1, "duration": 7200}]
        _, _, resume = self.k.pick_episode(1, 12, files, 1)
        self.assertEqual(resume, 0)

    def test_series_progress_is_not_merged(self):
        self.db.film(30, 2400, kind="series", tmdb=9)
        self.db.film(31, 2400, kind="series", tmdb=9)
        self.db.watch(1, 31, 1, 100, 2400, 10)
        _, _, resume = self.k.pick_episode(1, 30, [{"n": 1, "duration": 2400}], 1)
        self.assertEqual(resume, 0)

    def test_adopt_copies_freshest_row_to_primary_once_and_merges_seen(self):
        self.db.watch(1, 18, 1, 5000, 7200, 100, "f")
        self.db.watch(1, 19, 1, 50, 7200, 90, "f0")       # id, якого нема в групі, не береться
        self.k.watch_adopt(1, 12, [12, 18], 1)
        r = self.db.q("SELECT * FROM kino_watch WHERE uid=1 AND item_id=12 AND n=1")[0]
        self.assertEqual((r["pos"], r["dur"], r["ts"], r["seen"]), (5000, 7200, 100, "f"))
        self.assertEqual(len(self.db.q("SELECT * FROM kino_watch WHERE item_id=18")), 1)   # старий рядок на місці
        self.db.x("UPDATE kino_watch SET pos=1 WHERE item_id=12")
        self.k.watch_adopt(1, 12, [12, 18], 1)               # повторно не перезаписує недодивлене
        self.assertEqual(self.db.q("SELECT pos FROM kino_watch WHERE item_id=12")[0]["pos"], 1)

    def test_adopt_noop_for_single_item(self):
        self.k.watch_adopt(1, 12, [12], 1)
        self.assertEqual(self.db.q("SELECT COUNT(*) c FROM kino_watch")[0]["c"], 0)

    def test_scenario_a_done_under_b_stale_partial_under_primary(self):
        self.db.watch(1, 12, 1, 300, 7200, 50, "1")        # старий неповний під primary
        self.db.watch(1, 18, 1, 7100, 7200, 100, "2")      # додивлено під B
        self.k.watch_adopt(1, 12, [12, 18], 1)
        r = self.db.q("SELECT * FROM kino_watch WHERE item_id=12")[0]
        self.assertTrue(self.k.is_done(r["pos"], r["dur"]))
        self.assertEqual((r["pos"], r["ts"], r["seen"]), (7100, 100, "3"))

    def test_scenario_b_done_under_b_newer_partial_under_c_no_primary_row(self):
        self.db.film(25, 7200)                              # primary 12; B=18, C=25, у primary рядка нема
        self.db.watch(1, 18, 1, 7100, 7200, 100)
        self.db.watch(1, 25, 1, 400, 7200, 200)             # новіший, але неповний
        self.k.watch_adopt(1, 12, [12, 18, 25], 1)
        r = self.db.q("SELECT * FROM kino_watch WHERE item_id=12")[0]
        self.assertTrue(self.k.is_done(r["pos"], r["dur"]))
        self.assertEqual(r["ts"], 200)
        self.assertTrue(self.k.is_done(self.k.watch_latest(1, 25, 1)["pos"], 7200))

    def test_adopt_keeps_primary_done_and_other_users_untouched(self):
        self.db.watch(1, 12, 1, 7100, 7200, 10)
        self.db.watch(1, 18, 1, 100, 7200, 90)
        self.db.watch(2, 18, 1, 100, 7200, 90)
        self.k.watch_adopt(1, 12, [12, 18], 1)
        self.assertEqual(self.db.q("SELECT pos FROM kino_watch WHERE uid=1 AND item_id=12")[0]["pos"], 7100)
        self.assertEqual(self.db.q("SELECT COUNT(*) c FROM kino_watch WHERE uid=2 AND item_id=12")[0]["c"], 0)

    def test_done_rule_matches_kinoweb(self):
        for pos, dur in ((0, 0), (None, 100), (93, 100), (92, 100), (7000, 7200), (6900, 7200), (3000, 7200), (80, 100)):
            self.assertEqual(self.k.eng.watch_done(pos, dur), self.k.is_done(pos, dur), (pos, dur))


class HandoverTests(unittest.TestCase):
    def setUp(self):
        self.db = Database()
        self.k = load(self.db)
        self.db.film(12, 7200)
        self.db.film(18, 7201)

    def remove(self, iid):
        self.k.eng.watch_handover(self.db, iid)
        self.db.c.execute("UPDATE kino_items SET state='removed' WHERE id=?", (iid,))

    def test_removing_primary_moves_progress_to_new_primary(self):
        self.db.watch(1, 12, 1, 3000, 7200, 50, "a")
        self.db.watch(2, 12, 1, 7100, 7200, 60)            # ця людина додивилась
        self.remove(12)
        self.assertEqual(self.k.primary_id(18, 1), 18)
        r = {x["uid"]: x for x in self.db.q("SELECT * FROM kino_watch WHERE item_id=18")}
        self.assertEqual(r[1]["pos"], 3000)
        self.assertEqual(r[1]["seen"], "a")
        self.assertTrue(self.k.is_done(r[2]["pos"], r[2]["dur"]))
        _, _, resume = self.k.pick_episode(1, 18, [{"n": 1, "duration": 7201}], None)
        self.assertEqual(resume, 3000)

    def test_handover_merges_with_existing_row_keeping_done(self):
        self.db.watch(1, 12, 1, 7100, 7200, 50)            # додивлено під старим primary
        self.db.watch(1, 18, 1, 200, 7201, 80)             # новіший неповний під новим
        self.remove(12)
        r = self.db.q("SELECT * FROM kino_watch WHERE uid=1 AND item_id=18")[0]
        self.assertTrue(self.k.is_done(r["pos"], r["dur"]))

    def test_handover_takes_fresher_position_from_removed_primary(self):
        self.db.watch(1, 12, 1, 3000, 7200, 90)            # жива позиція на старому primary
        self.db.watch(1, 18, 1, 200, 7201, 50)             # старий неповний рядок під новим
        self.db.watch(2, 12, 1, 100, 7200, 10)             # у цієї людини новіший рядок під новим — лишається
        self.db.watch(2, 18, 1, 4000, 7201, 70)
        self.remove(12)
        r = {x["uid"]: x for x in self.db.q("SELECT * FROM kino_watch WHERE item_id=18")}
        self.assertEqual(r[1]["pos"], 3000)
        self.assertEqual(r[2]["pos"], 4000)
        _, _, resume = self.k.pick_episode(1, 18, [{"n": 1, "duration": 7201}], None)
        self.assertEqual(resume, 3000)

    def test_removing_last_or_unrelated_version_does_nothing(self):
        self.db.film(40, 9900)
        self.db.watch(1, 40, 1, 100, 9900, 5)
        self.remove(40)
        self.assertEqual(self.db.q("SELECT COUNT(*) c FROM kino_watch")[0]["c"], 1)
        self.k.eng.watch_handover(self.db, 12345)           # нема запису — без помилки

    def test_removing_non_primary_does_not_lose_anything(self):
        self.db.watch(1, 18, 1, 500, 7201, 70)
        self.remove(18)
        self.assertEqual(self.db.q("SELECT pos FROM kino_watch WHERE item_id=12")[0]["pos"], 500)

    def test_three_versions_primary_goes_to_next_smallest(self):
        self.db.film(25, 7200)
        self.db.watch(1, 12, 1, 900, 7200, 50)
        self.remove(12)
        self.assertEqual(self.db.q("SELECT pos FROM kino_watch WHERE item_id=18")[0]["pos"], 900)
        self.assertEqual(self.db.q("SELECT COUNT(*) c FROM kino_watch WHERE item_id=25")[0]["c"], 0)


class SeenCountsTests(unittest.TestCase):
    def test_viewers_counted_across_version_group_once(self):
        db = Database()
        k = load(db)
        db.film(12, 7200)
        db.film(18, 7201)
        db.film(25, 9900)                                  # інший монтаж — окремо
        db.watch(1, 12, 0, 10, 7200, 1)
        db.watch(1, 18, 0, 10, 7201, 2)                    # та сама людина — одна
        db.watch(2, 18, 0, 10, 7201, 3)
        db.watch(3, 25, 0, 10, 9900, 4)
        tree = ast.parse((ROOT / "kinonew.py").read_text(encoding="utf-8"))
        node = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_seen_counts")
        ns = {"core": SimpleNamespace(db=db), "kino_engine": k.kino_engine}
        exec(compile(ast.fix_missing_locations(ast.Module(body=[node], type_ignores=[])), "<seen>", "exec"), ns)
        seen = ns["_seen_counts"]()
        self.assertEqual(seen[12], {1, 2})
        self.assertEqual(seen[18], {1, 2})
        self.assertEqual(seen[25], {3})


class ContinueCardsTests(unittest.TestCase):
    def setUp(self):
        self.db = Database()
        self.k = load(self.db)
        self.db.film(12, 7200)
        self.db.film(18, 7201)
        self.db.film(30, 5400, tmdb=9, files=2)             # CD1/CD2
        self.db.c.execute("UPDATE kino_items SET meta=? WHERE id=30", (json.dumps(
            {"files": [{"n": 0, "duration": 2700}, {"n": 1, "duration": 2700}]}),))
        self.db.c.execute("ALTER TABLE kino_items ADD COLUMN title TEXT")
        self.db.c.execute("UPDATE kino_items SET title='T'")
        tree = ast.parse((ROOT / "kinonew.py").read_text(encoding="utf-8"))
        nodes = [n for n in tree.body if isinstance(n, ast.FunctionDef)
                 and n.name in ("_continue_html", "_is_hidden", "_hide_ids")]
        self.db.c.execute("CREATE TABLE kino_hidden(uid INTEGER, item_id INTEGER, ts INTEGER, PRIMARY KEY(uid, item_id))")
        K = SimpleNamespace(
            done_sql=lambda a="w": "0", item=lambda i: (self.db.q("SELECT * FROM kino_items WHERE id=?", (i,)) or [None])[0],
            version_group=self.k.version_group, movie_n=self.k.movie_n, is_done=self.k.is_done,
            meta_of=self.k.meta_of, ep_label=lambda f, n: "", poster_html=lambda it, c="": "", fmt_time=lambda s: str(int(s)),
            for_viewer=lambda it: it)                    # швидкий шлях; повільний — test_slow_version.py
        ns = {"core": SimpleNamespace(db=self.db), "K": K, "esc": str, "on_tv": lambda: False, "_seed_continue": lambda uid, hidden: [],
              "kino_engine": SimpleNamespace(group_key=lambda it: it["id"]), "_next_up": lambda *a: [],
              "_hide_form": lambda iid, title: ""}
        exec(compile(ast.fix_missing_locations(ast.Module(body=nodes, type_ignores=[])), "<cont>", "exec"), ns)
        self.cont = ns["_continue_html"]

    def test_one_card_per_group_with_freshest_progress(self):
        self.db.watch(1, 12, 0, 1000, 7200, 50)
        self.db.watch(1, 18, 0, 2000, 7201, 90)
        html = self.cont(1)
        self.assertEqual(html.count('class="kn-cont"'), 1)
        self.assertIn("продовжити з 2000", html)

    def test_freshest_done_in_group_hides_card(self):
        self.db.watch(1, 12, 0, 1000, 7200, 50)
        self.db.watch(1, 18, 0, 7100, 7201, 90)
        self.assertEqual(self.cont(1), "")

    def test_multifile_movie_cd1_cd2_not_merged(self):
        self.db.watch(1, 30, 0, 1000, 2700, 50)
        self.db.watch(1, 30, 1, 800, 2700, 40)
        self.assertEqual(self.cont(1).count('class="kn-cont"'), 2)


    def test_watchers_counts_one_row_per_person_in_group(self):
        self.db.watch(1, 12, 1, 3600, 7200, 10)
        self.db.watch(1, 18, 1, 5400, 7200, 20)           # та сама людина в іншій версії — не подвоюється
        self.db.watch(2, 18, 1, 1000, 7200, 5)
        w = {x["uid"]: x for x in self.k.watchers(12)}
        self.assertEqual(w[1]["dur"], 7200)
        self.assertEqual(w[1]["pos"], 5400)
        self.assertEqual(w[2]["pos"], 1000)


if __name__ == "__main__":
    unittest.main()
