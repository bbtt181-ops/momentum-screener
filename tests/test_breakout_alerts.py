"""Tests for the breakout-alert email (alert_mode = "breakout"). Run: python tests/test_breakout_alerts.py"""
import sys, types, datetime as dt, os, pathlib
REPO = os.environ.get('REPO', str(pathlib.Path(__file__).resolve().parents[1]))
sys.path.insert(0, REPO)
sys.modules.setdefault('yfinance', types.ModuleType('yfinance'))
if 'dotenv' not in sys.modules:
    try: import dotenv  # noqa
    except ImportError:
        d = types.ModuleType('dotenv'); d.load_dotenv = lambda *a, **k: None; sys.modules['dotenv'] = d
import pandas as pd, numpy as np
from config import ScreenerConfig
import breakout_alerts as ba, data_guard

ok = True
def check(name, cond):
    global ok
    print(('PASS ' if cond else 'FAIL ') + name); ok &= bool(cond)

cfg = ScreenerConfig()
exp = data_guard.expected_session_date()
def spy(last_above: bool, last_date=exp):
    idx = pd.bdate_range(end=pd.Timestamp(last_date), periods=260)
    c = np.full(len(idx), 100.0); c[-1] = 110.0 if last_above else 90.0
    return pd.DataFrame({'Close': c}, index=idx)

up = ba.market_regime(cfg, fetch=lambda s: spy(True))
down = ba.market_regime(cfg, fetch=lambda s: spy(False))
old = ba.market_regime(cfg, fetch=lambda s: spy(True, exp - dt.timedelta(days=20)))
broken = ba.market_regime(cfg, fetch=lambda s: (_ for _ in ()).throw(RuntimeError('no data')))
check('market up when SPY above its 200-day average', up['known'] and up['up'] is True)
check('market down when SPY below its 200-day average', down['known'] and down['up'] is False)
check('old SPY data counts as unknown, not as up or down', old['known'] is False)
check('a failed SPY download counts as unknown', broken['known'] is False)

def res(t, status, ok_=True):
    return {'ticker': t, 'ok': ok_, 'status': status, 'price': 50.0, 'ideal_entry': 49.5, 'stop': 45.0,
            'stop_pct': 9.1, 'distance_to_entry_pct': -0.01 if status == 'READY' else 0.01,
            'volume': {'RelativeVolume': 1.6}, 'consolidation': {'depth_pct': 0.14, 'days': 18}}
results = [res('ZZZ', 'BREAKOUT'), res('AAA', 'BREAKOUT'), res('BBB', 'READY'), res('CCC', 'WATCH'),
           res('DDD', 'PASSED'), res('EEE', 'BREAKOUT', ok_=False)]
bo = ba.select_breakouts(results)
check('only BREAKOUT stocks that scanned ok are alerts', [r['ticker'] for r in bo] == ['AAA', 'ZZZ'])
check('READY list holds READY stocks only', [r['ticker'] for r in ba.select_ready(results, 10)] == ['BBB'])
rej = dict(res('RRR', 'READY'), grade='REJECT')
check('REJECT stocks are shown in the READY list', 'RRR' in [r['ticker'] for r in ba.select_ready(results + [rej], 10)])
check('READY list can be turned off', ba.select_ready(results, 0) == [])

a, h = ba.alerts_and_held(bo, up, cfg);      check('market up: breakouts are alerted', len(a) == 2 and not h)
a, h = ba.alerts_and_held(bo, down, cfg);    check('market down: breakouts are held back', not a and len(h) == 2)
a, h = ba.alerts_and_held(bo, broken, cfg);  check('market unknown: breakouts are still alerted', len(a) == 2)
cfg2 = ScreenerConfig(); cfg2.breakout_alert_when_market_down = 'send'
a, h = ba.alerts_and_held(bo, down, cfg2);   check('"send" setting alerts even in a down market', len(a) == 2)

check('subject with alerts', ba.build_subject(bo, []).startswith('🚀') and '2 breakout' in ba.build_subject(bo, []))
check('subject when held back', ba.build_subject([], bo).startswith('🛑'))
check('subject with nothing', 'no breakouts' in ba.build_subject([], []))
html = ba.build_html(bo, [], ba.select_ready(results, 10), up, cfg, {'total': 6, 'scored': 5, 'skipped': 1}, 'q', None)
check('email shows stop and stop %', '45.00' in html and '9.1%' in html)
check('email shows base depth as a percent', '14%' in html)
check('email has no A+/A grade', 'A+' not in html and 'grade' not in html.lower())
txt = ba.build_plain_text([], bo, [], down, cfg, None)
check('held-back email names the tickers for information', 'AAA' in txt and 'ZZZ' in txt)

# distance_to_entry_pct is a fraction (-0.0036 = -0.36%); PG's real numbers from 18.12.2026
pg = dict(res('PG', 'READY'), ideal_entry=174.90911755371093, distance_to_entry_pct=-0.0035968323619314114)
def unmark(s): return s.replace('\u200e', '').replace('\u200f', '')   # invisible direction marks
pg_txt = unmark(ba.build_plain_text([], [], [pg], up, cfg, None))
pg_html = ba.build_html([], [], [pg], up, cfg, None, None, None)
check('text email shows distance to entry as -0.36%', '- PG: -0.36% ' in pg_txt)
check('HTML email shows distance to entry as -0.36%', '>-0.36%<' in pg_html)
nodist = dict(pg, distance_to_entry_pct=None)
check('missing distance shows a dash, not an error', '- PG: — ' in unmark(ba.build_plain_text([], [], [nodist], up, cfg, None)))

# stop % next to every READY stock, daily TradingView links, right-to-left
def link(t): return f'href="https://www.tradingview.com/chart/?symbol={t}&amp;interval=D"'
check('READY list shows the stop % in text and HTML', 'סטופ 9.1%' in pg_txt and '>Stop %</th>' in pg_html and '>9.1%<' in pg_html)
check('READY ticker opens the daily TradingView chart', link('PG') in pg_html)
check('breakout tickers open the daily TradingView chart', link('AAA') in html and link('ZZZ') in html)
held_html = ba.build_html([], bo, [], down, cfg, None, None, None)
check('held-back tickers open the daily TradingView chart', link('AAA') in held_html and link('ZZZ') in held_html)
check('BRK-B uses the TradingView symbol BRK.B', link('BRK.B') in ba.build_html([], [], [dict(pg, ticker='BRK-B')], up, cfg, None, None, None))
check('HTML email is right-to-left', html.startswith('<html dir="rtl"') and 'direction:rtl' in html and html.count('<table') == html.count('dir="rtl" width='))
check('text email lines are marked right-to-left', all(l.startswith('\u200f') for l in txt.split('\n') if l))

check('market line reads correctly up and down', 'מעל לממוצע 200' in ba._market_line(up, cfg) and 'מתחת לממוצע 200' in ba._market_line(down, cfg))

# same layout as the earlier emails (notify.py)
import notify
styled = ba.build_html([], [], [dict(pg, as_of=dt.date(2026, 12, 18))], up, cfg, {'total': 1}, 'q', 'pic')
old = notify.build_html_email([], 'q', 'pic', {'total': 1})
shared = ['width="600"', 'background-color:#181826;border-radius:18px', 'max-height:260px', 'font-size:17px;line-height:1.6;color:#e8e8f0', 'לא ייעוץ השקעות']
check('same card, image, quote and footer style as the earlier emails', all(x in styled and x in old for x in shared))
check('rows show the date of the prices', '18/12/2026' in styled)

class FakeSMTP:
    sent = []
    def __enter__(self): return self
    def __exit__(self, *a): return False
    def starttls(self): pass
    def login(self, u, p): pass
    def sendmail(self, f, to, m): FakeSMTP.sent.append(m)
okk, msg = ba.send_breakout_email('a@x', 'p', 'b@x', bo, [], [], up, cfg, {'total': 1}, smtp_factory=FakeSMTP)
check('email is sent through SMTP', okk and len(FakeSMTP.sent) == 1)
class BadSMTP(FakeSMTP):
    def login(self, u, p): raise OSError('auth failed')
okk, msg = ba.send_breakout_email('a@x', 'p', 'b@x', bo, [], [], up, cfg, None, smtp_factory=BadSMTP)
check('an SMTP failure is reported, not raised', okk is False and 'auth failed' in msg)
print('ALL PASS' if ok else 'SOME FAILED')
sys.exit(0 if ok else 1)
