"""Діагностика плеєра: розбір і санітизація «kino diag» без мережі та живої бази."""
import ast
import datetime as dt
import re
import types
import unittest
from pathlib import Path

NAMES = {'why_text', '_DIAG_KINDS', '_DIAG_NUM', '_DIAG_BUF', '_DIAG_FRAMES', '_DIAG_HLS', '_DIAG_WHY', 'diag_num', 'diag_text',
         'diag_log'}


def isolated():
    source = Path(__file__).resolve().parents[1] / 'kinoweb.py'
    tree = ast.parse(source.read_text(encoding='utf-8'))
    keep = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in NAMES:
            keep.append(node)
        elif isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id in NAMES for t in node.targets):
            keep.append(node)
    tree.body = keep
    logs, meta = [], {}
    core = types.SimpleNamespace(
        TZ=dt.timezone.utc,
        log=types.SimpleNamespace(warning=lambda fmt, *a: logs.append(fmt % a)),
        db=types.SimpleNamespace(meta=lambda k: meta.get(k), set_meta=lambda k, v: meta.__setitem__(k, v)))
    netlog = types.SimpleNamespace(diag=lambda *a: None)
    ns = dict(re=re, dt=dt, core=core, kino_netlog=netlog, primary_id=lambda iid, n: iid, W=types.SimpleNamespace(dirs=types.SimpleNamespace(name=lambda uid: 'coco')))
    exec(compile(ast.fix_missing_locations(tree), 'kinoweb_diag', 'exec'), ns)
    return ns, logs, meta


class DiagTests(unittest.TestCase):
    def setUp(self):
        self.ns, self.logs, self.meta = isolated()

    def test_stall_line(self):
        d = dict(k='stall', v=3.2, w='buffer', pos=612, b='580-612', e=1, f='12/9000', rs=2, ns=2, h='L2/F345')
        self.assertEqual(self.ns['diag_text'](d),
                         'stall 3.2с на 612с буфер 580-612 край=так кадри 12/9000 hls L2/F345 rs=2 ns=2 (buffer)')
        self.assertTrue(self.ns['diag_log'](8, 'k8', 4, 'Mozilla/5.0 Chrome', d))
        self.assertEqual(self.logs[0][:36], 'kino diag kk8/4 coco ПК stall 3.2с н'[:36])
        self.assertEqual(sum(v for k, v in self.meta.items() if k.endswith(':stall')), 1)

    def test_seek_and_old_formats(self):
        t = self.ns['diag_text']
        self.assertTrue(t(dict(k='seek', v=2, pos=5, b='0-9', e=0)).startswith('seek 2.0с на 5с буфер 0-9 край=ні'))
        self.assertEqual(t(dict(k='jump', v=-2.26, w='tick', pos=70)), 'jump -2.3с (tick) на 70с')

    def test_app_why_version_and_new_kinds(self):
        t = self.ns['diag_text']
        self.assertEqual(t(dict(k='stall', v=4, w='buf x1/7s 420k 3s', pos=9)), 'stall +4.0с (buf x1/7s 420k 3s) на 9с')
        self.assertEqual(t(dict(k='reconnect', v=4.2, w='380k', pos=9)), 'reconnect буфер 4.2с (380k) на 9с')
        self.assertEqual(t(dict(k='cant', v=4003, w='ERROR_CODE_DECODING_FORMAT_EXCEEDS_CAPABILITIES', pos=0)),
                         'cant 4003 (ERROR_CODE_DECODING_FORMAT_EXCEEDS_CAPABILITIES) на 0с')
        self.assertTrue(self.ns['diag_log'](1, 'k1', 0, 'KinoTV/1 v25', dict(k='reconnect', v=1, pos=1)))
        self.assertIn(' ТВ v25 reconnect ', self.logs[-1])

    def test_rejects_unknown_and_garbage(self):
        t = self.ns['diag_text']
        self.assertIsNone(t(dict(k='evil', v=1)))
        self.assertIsNone(t(None))
        self.assertIsNone(t(['stall']))
        self.assertIsNone(t(dict(k=['stall'])))
        self.assertFalse(self.ns['diag_log'](1, 'k1', 0, '', dict(k='x')))

    def test_no_line_injection(self):
        t = self.ns['diag_text']
        evil = '580-612\nWARNING fake line'
        out = t(dict(k='stall', v=1, b=evil, f='1/2\r\nx', h='L2\nF1', w='buf\nfer', pos=1, e=1))
        self.assertNotRegex(out, r'[\x00-\x1f\x7f  ]')
        self.assertIn('буфер ?', out)
        self.assertNotIn('кадри', out)
        self.assertNotIn('hls', out)
        self.assertNotIn('buf', out.split('буфер')[0])
        self.assertNotRegex(t(dict(k='jump', v=1, w='a\nb', pos=1)), r'[\x00-\x1f\x7f]')
        self.assertIn('?', t(dict(k='seek', v=1, b='9' * 500, pos=1)))
        self.assertIn('буфер ?', t(dict(k='stall', v=1, b='1-2|' * 50 + '1-2', pos=1)))

    def test_numbers(self):
        t = self.ns['diag_text']
        for bad in ('x', True, float('nan'), None, [1], 1e30, float('inf'), 10 ** 400, -10 ** 400):
            out = t(dict(k='stall', v=bad, pos=bad, b='1-2'))
            self.assertIsNotNone(out)
            self.assertLessEqual(len(out), 200)
        self.assertIn('rs=', t(dict(k='stall', v=1, b='1-2', rs=4, ns=3)))
        self.assertNotIn('rs=', t(dict(k='stall', v=1, b='1-2', rs=9, ns=3)))
        self.assertNotIn('rs=', t(dict(k='stall', v=1, b='1-2', rs=True, ns=1)))

    def test_length_cap(self):
        out = self.ns['diag_text'](dict(k='stall', v=1, b='1-2', h='a' * 24, f='1/1', w='w' * 20, rs=1, ns=1, pos=1))
        self.assertLessEqual(len(out), 200)


if __name__ == '__main__':
    unittest.main()
