# Reading What the PBoC Does Not Say

A sentence-level comparison of the People's Bank of China's *Monetary Policy Report*

Pengyu Mao · December 2026

## Summary

From my perspective, what the PBoC stops saying in its quarterly report can be as informative as what it says. The report follows almost the same template every quarter, so when a figure or a phrase that has been there for years disappears, it is usually a choice rather than an accident. I built a tool that turns 103 reports from 2001 to 2026 into about 58,000 citable sentences and compares each report with the previous one sentence by sentence. In this case, a missing figure can be found in seconds rather than by reading two reports of more than 50 pages side by side.

The project started as a search tool in my internship. Since then, I have extended it to text comparison and signal detection. The code is public at [macro-policy-workbench-public](https://github.com/AreteMao/macro-policy-workbench-public).

English glosses of the Chinese quotes are my own translation. Every Chinese quote in this report was checked word for word against the cited sentence by the tool.

## 1. What the Q3 2026 report stopped saying

When I ran the tool on the Q3 2026 report (published on 11 November 2026) against Q2, it flagged 28 items in its confirmed scope.

| Signal | Items |
|---|---:|
| Silence: a figure that had been reported for a long time is gone | 10 |
| Gap: a phrase that had been used for a long time is gone | 2 |
| Flip: the same indicator changes direction | 16 |

Two of them are shown below, followed by one flip that should not be trusted.

### 1.1 A silent figure: growth of fixed-asset investment

| | Q2 2026 report | Q3 2026 report |
|---|---|---|
| Total investment | 全国固定资产投资（不含农户）22.6万亿元，同比下降5.7%<br>*22.6 trillion yuan, down 5.7% year on year* | 全国固定资产投资（不含农户）33.4万亿元，其中知识产权产品投资同比增长9.3%<br>*33.4 trillion yuan, of which investment in intellectual property products grew 9.3%* |
| High-tech investment | 高技术产业投资同比增长4.6%，高于全部投资10.3个百分点<br>*up 4.6%, 10.3 points above total investment* | 高技术产业投资同比增长4.9%，高于全部投资12.1个百分点<br>*up 4.9%, 12.1 points above total investment* |

<sub>Q2 2026 report, Part 4, sentences 1075 and 1076. Q3 2026 report, Part 4, sentences 439 and 440.</sub>

The growth rate of total investment had appeared in 83 reports in a row since Q4 2005, and it is missing in Q3 2026. However, the number can still be worked out from the same paragraph. To be specific, if high-tech investment grew 4.9% and this was 12.1 points above total investment, then total investment fell 7.2% (4.9 - 12.1 = -7.2). The same calculation on the Q2 report gives 4.6 - 10.3 = -5.7, which matches the figure the PBoC reported. In this case, the decline became deeper, and the paragraph now talks about the structure of investment rather than the total.

I cannot know why the figure was dropped. Still, when a number has been reported for 83 quarters and disappears in the quarter it gets worse, it deserves a reader's attention.

### 1.2 A phrase that dropped out: prices as "an important consideration"

Since Q1 2024, every report had said that pushing prices back up is an important consideration for monetary policy. The wording changed twice, but the idea stayed for ten reports in a row. The phrase never appeared in any report before 2024.

| Reports | Wording |
|---|---|
| 2024 Q1 to Q2 | 把维护价格稳定、推动价格温和回升作为把握货币政策的重要考量<br>*make keeping prices stable and pushing prices to rise moderately an important consideration in monetary policy* |
| 2024 Q3 to 2025 Q3 | 把促进物价合理回升作为把握货币政策的重要考量<br>*make a reasonable rise in prices an important consideration in monetary policy* |
| 2025 Q4 to 2026 Q2 | 把促进经济稳定增长、物价合理回升作为货币政策的重要考量<br>*make stable growth and a reasonable rise in prices an important consideration of monetary policy* |
| 2026 Q3 | No such sentence |

<sub>Searched sentence by sentence in all 103 reports. Examples: 2024 Q1 sentence 7396, 2024 Q3 sentence 6112, 2026 Q2 sentence 1191.</sub>

The Q3 sentence that the tool paired with the old one keeps most of its words, like "增强货币政策前瞻性灵活性针对性" (making monetary policy more forward-looking, flexible and targeted). It also still says that money growth should match "价格总水平预期目标" (the expected target for the general price level). Hence, the price target is still there, but the clause that made price recovery a priority is gone. This kind of change is easy to miss by eye, because the new sentence looks almost the same as the old one.

### 1.3 A flip that a person should reject

Flips are the noisiest signal. For example, the tool flagged CGPI, the corporate goods price index monitored by the PBoC, which is a real change in direction:

- Q2: 中国人民银行监测的企业商品价格（CGPI）同比下降1.1%
- Q3: 中国人民银行监测的1-9月企业商品价格（CGPI）同比上涨2.1%

However, it also flagged the overnight and one-week Shibor, because the Q2 report compared with the end of last year (较上年末分别上升3个和下降50个基点) while the Q3 report compared with the same period last year (较上年同期分别下降2个和4个基点). The tool shows this change of baseline next to the flip, so a reader can see in one line that the flip is not real. Therefore, every flip comes with both sentences, and the final judgement is left to the reader.

## 2. Two ideas behind the tool

### 2.1 Make every sentence comparable

First, the text has to be clean before anything can be compared. With the help of MinerU, a document parsing model that runs locally, each PDF is turned into blocks with their reading order and tables. Then my rules remove page numbers and tables of contents, and join paragraphs that are split across pages. In a check of 57,366 sentences, only 0.14% ended a paragraph without end punctuation. For example, some older PDFs split numbers like "12.1%" into "1 2. 1%", which would break any comparison of figures, so these were repaired after parsing.

Second, numbers are separated from words. When a sentence is stored, its figures and dates are pulled out as separate variables with their indicator and unit. The rest of the sentence becomes a template, with ⟨N⟩ for numbers and ⟨T⟩ for time. In this case, the tool can tell a data update, where only the numbers changed, from a rewording, where the words changed. This matters because many sentences in the data sections change their numbers every quarter, while the informative part is usually the wording. Below is the Shibor sentence from section 1.3 as the tool shows it. `[-...-]` is deleted text and `{+...+}` is added text.

```
⟨T⟩，隔夜和1周Shibor分别为⟨N⟩和⟨N⟩，较⟨T⟩分别[-上升-]{+下降+}⟨N⟩个和[-下降-]⟨N⟩个基点。
```

The same sentences are the basis for search. When a user asks a question, the tool searches in two ways. One is by meaning, using the cosine similarity of embeddings. The other is by words, using Chinese word segmentation with a dictionary of policy terms and PostgreSQL full-text search. Each way returns its top 60 passages, and the two lists are merged by rank with reciprocal rank fusion, so the scores of the two ways never need to be put on the same scale. Every passage keeps the IDs of its sentences, which enables every answer to cite the exact sentence.

There is no reranking model yet. Even so, hybrid search found the full evidence in the top 5 for 27 of 30 test questions, compared with 25 for keyword search alone (section 4). A reranking model is the next step, and the same 30 questions can show whether it is worth the cost.

### 2.2 Read the changes as policy signals

First, each report is aligned with the previous one sentence by sentence. This idea came from my economics background. When economists read a new PBoC report, the first question is usually what changed from the last one. There is also a finance paper with the same idea. In "Lazy Prices" (Cohen, Malloy and Nguyen, *Journal of Finance*, 2020), changes in the text of company annual reports predict stock returns.

To be specific, for each sentence in the new report, the tool scores possible matches in the old report with a logistic regression on 18 features, like the embedding similarity and the overlap of the templates, and then makes a one-to-one assignment. Pairs with only new numbers are marked as data updates, and pairs with new words are marked as rewordings. Sentences without a pair are marked as added or deleted. The tool can also compare a report with the same quarter one year earlier, which works like a seasonal adjustment for text. In this case, a change that only comes from the time of year is less likely to look like a policy change.

| Q3 2026 against Q2 2026 | Sentences |
|---|---:|
| Paired | 391 |
| of which unchanged | 71 |
| of which data updates | 108 |
| of which rewordings | 212 |
| Added | 224 |
| Deleted | 246 |

Second, the tool reads what went missing. When I was reading the reports, I found that the PBoC sometimes drops a figure or a phrase rather than reporting a bad number or changing its stance openly. In the strict scope, a silence or a gap means that a core figure or phrase appeared in at least 8 reports in a row and is missing now. A flip means that the same indicator changes direction, like 多增 (a larger increase) becoming 少增 (a smaller increase). Signals cover the reports from Q1 2016. Every signal is a candidate rather than a conclusion. It comes with the old and new sentences and its history, and a person makes the final judgement.

## 3. Demo

The tool is a local server that Claude Code or Codex can call, so a user asks questions in plain Chinese or English and gets answers with sentence-level sources. Two of its checks are shown here.

### 3.1 Hybrid search finds the passage that keywords miss

Question: 常备借贷便利余额和利率 (the balance and rates of the Standing Lending Facility), in the Q3 2026 report.

| Rank | Hybrid (default) | Keywords only |
|---:|---|---|
| 1 | Part 1, loan and deposit rates | Part 1, Box 2 on international comparison of interest rates |
| 2 | **Part 2, SLF and MLF operations, with the SLF balance and its rates** | Part 3, money market |
| 3 | Part 3, money market | Part 1, Box 2, continued |

The keyword search was probably distracted by Box 2, because it uses the word 利率 (interest rate) many times. The hybrid search put the right passage second.

### 3.2 The quote check catches a wrong digit

Before an answer is delivered, every quote is checked against the sentence it cites. To test the check, I changed 4.9% to 4.8% in the quote from section 1.1 (高技术产业投资同比增长4.8%), and the tool rejected it because the text is not in sentence 440. The other 12 quotes in the same check passed.

## 4. Test results

These are internal tests with small samples. The 30 search questions and the 30 signal cases were labelled by one person and chosen to cover specific situations rather than sampled at random. The signal cases use constructed text. Hence, the numbers below show the order of magnitude and the weak points, not a published accuracy.

**Search.** 30 questions on the Q3 2024 to Q3 2026 reports, with the report given in each question. A question counts as solved when the top passages contain all the labelled evidence.

| | Keywords only | Hybrid (default) |
|---|---:|---:|
| Full evidence in the top 5 | 25 / 30 | 27 / 30 |
| Full evidence at rank 1 | 15 / 30 | 21 / 30 |
| Questions on figures and multiple evidence, full evidence at rank 1 | 4 / 10 | 9 / 10 |

**Alignment.** The gold set has 450 sentence pairs, labelled separately by two models (Claude and DeepSeek), with disagreements settled by a person (κ = 0.80). It is split by report into 286 pairs for training and 164 for testing.

| `align_v6` on the 164 test pairs | Precision | Recall | F1 |
|---|---:|---:|---:|
| Scoring single pairs | 0.950 | 0.894 | 0.921 |
| After aligning whole reports | 0.969 | 0.741 | 0.840 |

When two sentences are paired, they are almost always right. However, about a quarter of the pairs that should match are missed, and each miss shows up as one deleted and one added sentence. Part of this loss is not an error, because the report summary repeats sentences from the main text and the alignment pairs summary with summary and main text with main text. In a manual check of three subsections of the Q3 2026 comparison, 13 of 15 groups were paired exactly.

**Signals.** 5 positives and 5 hard negatives for each kind, in the strict scope. The hard negatives are close to the line on purpose, like a synonym or a move to another section.

| | Positives flagged | False alarms on hard negatives |
|---|---:|---:|
| Silence | 5 / 5 | 0 / 5 |
| Gap | 5 / 5 | 2 / 5 |
| Flip | 5 / 5 | 3 / 5 |

The two gap errors were phrases that were reworded with synonyms. The three flip errors mixed different things, like year-on-year with month-on-month growth, or exports with imports. This is why every signal comes with its sentences.

## 5. Limits and next steps

First, the tests are small, and search without a given report has not been tested yet. Second, I have not tested whether the signals lead anything, like a policy change or a move in the data. Hence, the next step is to test the signals on history. To be specific, when a figure went silent in the past, did the data or the policy change in the following quarters? Besides, I plan to add a reranking model and test it on the same 30 questions.

The tool runs on my own computer. The public repository has the code and the test data, but not the database or the original files.

## Links

- Code: [github.com/AreteMao/macro-policy-workbench-public](https://github.com/AreteMao/macro-policy-workbench-public)
- Full test report (in Chinese): [eval/release_v0](../eval/release_v0/README.md)
- Project README: [English](../README.en.md) · [中文](../README.md)
