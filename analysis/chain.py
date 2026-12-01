"""跨期句子链条：沿 align_v6 的主配对（link 为空的行）往回走。拆分、合并组只走主配对那一行，否则链条会被带到另一件事上
（903“动用人民币余额”经 2015Q2 的合并行会接到 2013 年起的“共开展交易”）。只用来认话题断、季节性，给删除句附链条期数。"""

from __future__ import annotations

ALIGNER = "align_v6"
SEASON_LAG = 4             # 季节性：去年同季度（往回 4 期）有，中间 3 期都没有


class Chain:
    def __init__(self, conn, series: str = "pbc_mpr") -> None:
        self.periods = [r[0] for r in conn.execute(
            """SELECT d.period_label FROM document d JOIN doc_series ds ON ds.series_id = d.series_id
               WHERE ds.code = %s AND d.canonical_version_id IS NOT NULL ORDER BY d.period_start""", (series,))]
        self.index = {p: i for i, p in enumerate(self.periods)}
        self.period_of: dict[int, str] = dict(conn.execute(
            """SELECT s.sentence_id, d.period_label FROM sentence s
               JOIN document d ON d.canonical_version_id = s.version_id JOIN doc_series ds ON ds.series_id = d.series_id
               WHERE ds.code = %s""", (series,)).fetchall())
        self.back: dict[str, dict[int, int]] = {"prev": {}, "yoy": {}}
        for ctype, new, old in conn.execute(
                """SELECT c.compare_type, sc.new_sentence_id, sc.old_sentence_id
                   FROM comparison c JOIN document d ON d.canonical_version_id = c.new_version_id
                   JOIN doc_series ds ON ds.series_id = d.series_id
                   JOIN sentence_change sc ON sc.comparison_id = c.comparison_id
                   WHERE ds.code = %s AND c.aligner = %s AND c.compare_type IN ('prev', 'yoy')
                     AND sc.match = 'paired' AND sc.link IS NULL
                   ORDER BY c.comparison_id, sc.change_id""", (series, ALIGNER)):
            self.back[ctype][new] = old

    def run(self, sid: int) -> tuple[int, str | None]:
        """连续期数 L（含这句所在的一期）和最早一期：沿相邻期主配对一期一期往回走。"""
        n, cur = 1, sid
        while cur in self.back["prev"] and n <= len(self.periods):
            cur = self.back["prev"][cur]
            n += 1
        return n, self.period_of.get(cur)

    def seen(self, sid: int, n: int) -> set[int]:
        """往回 n 期（含这句所在的一期）里，沿相邻期和同比两种主配对能走到哪几期：返回往回的期数（0 = 本句所在期）。"""
        p0 = self.index.get(self.period_of.get(sid, ""))
        if p0 is None:
            return {0}
        lo, reached, stack, done = p0 - n + 1, {p0}, [sid], {sid}
        while stack:
            s = stack.pop()
            for kind in ("prev", "yoy"):
                o = self.back[kind].get(s)
                if o is None or o in done:
                    continue
                p = self.index.get(self.period_of.get(o, ""))
                if p is None or p < lo:
                    continue
                done.add(o)
                reached.add(p)
                stack.append(o)
        return {p0 - p for p in reached}

    def seasonal(self, sid: int) -> bool:
        offs = self.seen(sid, SEASON_LAG + 1)
        return SEASON_LAG in offs and not offs & set(range(1, SEASON_LAG))
