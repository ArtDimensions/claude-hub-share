# -*- coding: utf-8 -*-
"""自動叫醒的規則。Mac 與 Windows 用同一份 wake.py，所以只在這裡測一次。"""
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'client'))
import wake   # noqa: E402

A, B = 'aaaaaaaa-0000-4000-8000-000000000001', 'bbbbbbbb-0000-4000-8000-000000000002'
LA, LB = 'local_22222222-0000-4000-8000-000000000001', 'local_11111111-0000-4000-8000-000000000002'


class Wake(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.app = os.path.join(self.tmp.name, 'app')
        self.w = wake.Wake(os.path.join(self.tmp.name, 'wake.json'), [self.app])
        self.card(LA, A)
        self.card(LB, B)

    def card(self, local, sid, **kw):
        os.makedirs(os.path.join(self.app, 'x', 'y'), exist_ok=True)
        with open(os.path.join(self.app, 'x', 'y', local + '.json'), 'w', encoding='utf-8') as f:
            json.dump(dict({'sessionId': local, 'cliSessionId': sid, 'isArchived': False}, **kw), f)

    def test_asked_then_claimed_once(self):
        self.w.ask(A, 1000)
        self.assertEqual(self.w.state(A, 1001), 'waking')
        job = self.w.claim({A}, 1001)
        self.assertEqual(job['session'], LA)
        self.assertEqual(job['text'], wake.TEXT)
        self.assertIsNone(self.w.claim({A}, 1002))

    def test_many_sessions_race_for_one_job(self):
        self.w.ask(A, 1000)
        got = []
        ts = [threading.Thread(target=lambda: got.append(self.w.claim({A}, 1001))) for _ in range(12)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        self.assertEqual(len([g for g in got if g]), 1)

    def test_nobody_claims(self):
        """Claude App 沒開：不能一直掛著，隔天打開 App 才突然叫醒一堆 session。"""
        self.w.ask(A, 1000)
        late = 1000 + wake.CLAIM_WITHIN + 1
        self.assertEqual(self.w.state(A, late), 'failed')
        self.assertIsNone(self.w.claim({A}, late))

    def test_claimed_but_never_started(self):
        self.w.ask(A, 1000)
        self.w.claim({A}, 1001)
        self.assertEqual(self.w.state(A, 1002), 'waking')
        self.assertEqual(self.w.state(A, 1002 + wake.START_WITHIN), 'failed')

    def test_tool_refused(self):
        self.w.ask(A, 1000)
        self.w.done(self.w.claim({A}, 1001)['id'], False, 1001)
        self.assertEqual(self.w.state(A, 1002), 'failed')

    def test_unknown_job_changes_nothing(self):
        self.w.ask(A, 1000)
        self.w.done('nope', False, 1000)
        self.assertEqual(self.w.state(A, 1001), 'waking')

    def test_messages_in_a_row_wake_once(self):
        for t in range(1000, 1010):
            self.w.ask(A, t)
        self.assertTrue(self.w.claim({A}, 1010))
        self.w.ask(A, 1011)              # 已經有人去叫了，還沒起來
        self.assertIsNone(self.w.claim({A}, 1012))

    def test_spacing_and_hourly_limit(self):
        t, woken = 1000, 0
        for _ in range(20):
            self.w.ask(A, t)
            woken += bool(self.w.claim({A}, t))
            t += wake.SPACING + 1
        self.assertEqual(woken, wake.PER_HOUR)
        self.assertEqual(self.w.state(A, t), 'failed')
        self.w.ask(A, t + 3600)
        self.assertTrue(self.w.claim({A}, t + 3600))

    def test_too_soon_waits_instead_of_being_lost(self):
        self.w.ask(A, 1000)
        self.w.done(self.w.claim({A}, 1000)['id'], True, 1000)
        soon = 1000 + wake.START_WITHIN + 1
        self.assertLess(soon, 1000 + wake.SPACING)
        self.w.ask(A, soon)
        self.assertIsNone(self.w.claim({A}, soon))
        self.assertEqual(self.w.state(A, soon), 'waking')
        self.assertTrue(self.w.claim({A}, 1000 + wake.SPACING))

    def test_only_current_receivers(self):
        """🔒 檔案裡寫了別的 session 也不叫：只叫現在負責收信、而且沒開的。"""
        self.w.ask(A, 1000)
        self.assertIsNone(self.w.claim({B}, 1001))
        self.assertIsNone(self.w.claim(set(), 1001))

    def test_archived_or_unknown_session(self):
        """封存是使用者收起來的，不替他打開。"""
        self.card(LA, A, isArchived=True)
        self.w.ask(A, 1000)
        self.assertIsNone(self.w.claim({A}, 1001))
        self.assertEqual(self.w.state(A, 1002), 'failed')
        self.w.ask('cccccccc-0000-4000-8000-000000000003', 1000)
        self.assertIsNone(self.w.claim({'cccccccc-0000-4000-8000-000000000003'}, 1001))

    def test_card_must_be_exact(self):
        """🔒 別的欄位提到這個 ID、或代號格式不對，都不算。"""
        self.card(LA, B, title='接續 ' + A)
        self.w.ask(A, 1000)
        self.assertIsNone(self.w.claim({A}, 1001))
        self.card(LA, B)
        self.card('local_bad', A)
        self.w.ask(A, 5000)
        self.assertIsNone(self.w.claim({A}, 5001))

    def test_one_bad_target_does_not_block_the_next(self):
        self.card(LA, A, isArchived=True)
        self.w.ask(A, 1000)
        self.w.ask(B, 1001)
        self.assertEqual(self.w.claim({A, B}, 1002)['session'], LB)

    def test_broken_file(self):
        with open(self.w.path, 'w') as f:
            f.write('{"x": 3, broken')
        self.assertIsNone(self.w.state(A, 1000))
        self.w.ask(A, 1000)
        self.assertTrue(self.w.claim({A}, 1001))
        with open(self.w.path, 'w') as f:
            json.dump({A: 'x', B: {'at': 'y'}}, f)
        self.assertIsNone(self.w.claim({A, B}, 1002))

    def test_flag_exists_only_while_waiting(self):
        """每個開著的 session 每兩秒看一次這個小檔；沒有工作時不啟動任何程式。"""
        self.assertFalse(os.path.exists(self.w.flag))
        self.w.ask(A, 1000)
        self.assertTrue(os.path.exists(self.w.flag))
        self.w.claim({A}, 1001)
        self.assertFalse(os.path.exists(self.w.flag))

    def test_flag_tells_when_to_stop_looking(self):
        """領取一直失敗時旗標會留著；寫明到什麼時候為止，外掛才不會一直啟動程式。"""
        self.w.ask(A, 1000)
        with open(self.w.flag) as f:
            self.assertEqual(f.read(), '1000 %d' % (1000 + wake.CLAIM_WITHIN))

    def test_opened_then_closed_again(self):
        """剛叫醒就被關掉：之後的訊息要能再叫，也不能說上次失敗。"""
        self.w.ask(A, 1000)
        self.w.claim({A}, 1001)
        self.w.settle({A}, 1003)
        self.assertIsNone(self.w.state(A, 1100))
        self.w.ask(A, 1010)
        self.assertEqual(self.w.state(A, 1010), 'waking')
        self.assertIsNone(self.w.claim({A}, 1010))          # 間隔照樣要守
        self.assertTrue(self.w.claim({A}, 1001 + wake.SPACING))

    def test_opened_by_hand_while_waiting(self):
        self.w.ask(A, 1000)
        self.w.settle({A}, 1001)
        self.assertFalse(os.path.exists(self.w.flag))
        self.assertIsNone(self.w.claim({A}, 1002))

    def test_settle_writes_only_when_something_changed(self):
        self.w.ask(A, 1000)
        before = os.stat(self.w.path).st_mtime_ns
        self.w.settle({B}, 1001)
        self.assertEqual(os.stat(self.w.path).st_mtime_ns, before)

    def test_stuck_lock_gives_up(self):
        """別的程式卡住鎖：收信不能跟著停。"""
        with wake._locked(self.w.path + '.lock'), mock.patch.object(wake, 'LOCK_WITHIN', 0.2):
            t = time.time()
            self.assertRaises(OSError, self.w.ask, A, 1000)
            self.assertLess(time.time() - t, 2)

    def test_full_disk_leaves_no_litter(self):
        with mock.patch.object(wake.os, 'replace', side_effect=OSError(28, '磁碟滿了')):
            self.assertRaises(OSError, self.w.ask, A, 1000)
        self.assertEqual([f for f in os.listdir(self.tmp.name) if f not in ('app', 'wake.json.lock')], [])

    def test_busy_file_is_not_taken_as_empty(self):
        """Windows 防毒鎖住檔案：當成空的再存回去，一小時的次數會歸零。"""
        self.w.ask(A, 1000)
        real, busy = open, [3]

        def flaky(p, *a, **kw):
            if p == self.w.path and busy[0]:
                busy[0] -= 1
                raise PermissionError(13, '被佔用')
            return real(p, *a, **kw)
        with mock.patch('builtins.open', flaky):
            self.assertEqual(self.w.state(A, 1001), 'waking')
            busy[0] = 10 ** 6
            self.assertIsNone(self.w.state(A, 1001))       # 只是給管理頁看的，讀不到不能連累狀態回報
            self.assertRaises(PermissionError, self.w.ask, B, 1001)
        self.assertEqual(self.w.state(A, 1001), 'waking')

    def test_flag_that_cannot_be_removed(self):
        """已經領走了，旗標刪不掉也要把工作交出去，不然這次就白領了。"""
        self.w.ask(A, 1000)
        with mock.patch.object(wake.os, 'remove', side_effect=PermissionError(13, '被佔用')):
            self.assertTrue(self.w.claim({A}, 1001))

    def test_newest_card_decides(self):
        """有好幾千份紀錄，從最近用過的找起，找到就停。"""
        opened = []
        real = open
        for i, f in enumerate((LB, LA)):
            os.utime(os.path.join(self.app, 'x', 'y', f + '.json'), (100 + i, 100 + i))

        def spy(p, *a, **kw):
            opened.append(os.path.basename(str(p)))
            return real(p, *a, **kw)
        with mock.patch('builtins.open', spy):
            self.assertEqual(self.w.find(A), LA)
        self.assertEqual(opened, [LA + '.json'])

    def test_text_has_no_slack_content(self):
        self.assertNotIn('%', wake.TEXT)
        self.assertNotIn('{', wake.TEXT)


if __name__ == '__main__':
    unittest.main()
