# 改写标签样例

`tests/test_rewrite_labels.py` 用。目录名就是 run 名称（`rewrite_class_sample`）。

- `labels/…__handbook.jsonl`：合法文件。前 8 组是手册 `rewrite_guideline.md` 里 2026Q3 的样例，`annotator` 写 `human:handbook`；
  `1116>484+485` 不是手册样例，为测“组内的数据更新行不写”加的。
- `labels/…__bad.jsonl`：故意出错的文件：实质没写改在哪、措辞写了改在哪、依据超长、组不存在、同一组写了两次。入库时整份跳过。
- `rows.json`：这几组在 2026Q3 对 2026Q2（comparison 1387）里的配对行，供测试在空的库里建对比用。

手册改了以后，把文件头的 `guide` 换成新的指纹前 8 位。
