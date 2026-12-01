"""测试用：信号不从库里读，用 analysis.signals 在内存里现算（正式库要等用户跑 analysis.signals run）。"""

from unittest import mock

from analysis.signals import Engine
from rag import summary as sm

_ENGINE: dict[int, Engine] = {}
_DONE: dict[tuple, sm.Loaded] = {}


def engine(conn) -> Engine:
    key = id(conn)
    if key not in _ENGINE:
        _ENGINE[key] = Engine(conn)
    return _ENGINE[key]


def loaded(conn, cid: int) -> sm.Loaded:
    """comparison_id → 这组对比的信号。标签变了（测试里会换）要重算，所以键里带上标签的指纹。"""
    from analysis import rewrite_labels, signals
    stamp = signals.labels_stamp(rewrite_labels.comparison_labels(conn, cid))
    key = (id(conn), cid, stamp)
    if key not in _DONE:
        e = engine(conn)
        new, old = conn.execute("SELECT new_version_id, base_version_id FROM comparison WHERE comparison_id = %s", (cid,)).fetchone()
        of = e.corpus.period_of_version
        _DONE[key] = sm.from_result(e.compute(cid, of[new], of[old]))
    return _DONE[key]


def patches() -> list:
    """让 prepare_comparison 用内存里的信号。"""
    return [mock.patch.object(sm, "not_ready", lambda conn, cid: None),
            mock.patch.object(sm, "load_signals", loaded)]


def build(conn, period: str, against: str = "prev", **kw) -> sm.ChangeSummary:
    e = engine(conn)
    cid, _new, _old = e.comparison(period, against)
    return sm.build(conn, period, loaded(conn, cid), against=against, **kw)
