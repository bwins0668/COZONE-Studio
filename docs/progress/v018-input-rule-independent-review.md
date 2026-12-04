# v0.18 输入声明规则的独立静态审查

状态：**仅静态发现，未由本代理执行函数或测试，不称独立运行复现**。2026-11-13按root授权读取 `tests/test_v018_link_ends.py`、冻结参考 `ref_links/ref_link_start`、v0.18声明调用点和现有mutant表，发现以下两个具体false-accept分支。root已交G1先红后作窄修；本代理不改测试/产品，不启动负载，不扩大fuzz或重构。

## 范围与当时状态

root报告G1此前整v0.18 pins+linkends为85 passed且12个mutant全部拒绝；本代理没有独立重跑此结果。新声明仅调整archive/inner字面相邻、真实源位置和text=None抽象列表边界，旧GOLDEN/MUTANTS不改。曾被mutant击穿的old==new无条件捷径已经撤去，本审查不建议恢复它。

本轮静态发现针对 `link_ends_declared_v018` 的两个分支：当时入口没有new去重约束；extras按裸host来源位置直接登记，未排除仍被保留外层URL覆盖的位置。下述推导依据当时源码（set检查约第165行、extras来源约第144–170行、最终排序约第191行），之后若G1修复行号会移动。

## 例一：重复已有结果逃过set与排序检查

定义完整值：

```python
IG = "https://www.instagram.com/p/AbCdEfGhI/?igsh=YWJjZA=="
X = "https://x.com/alice/status/123"
text = IG + X
old = [IG + X]
correct = [IG, X]
bad = [IG, X, X]
```

完整原文为：

```text
https://www.instagram.com/p/AbCdEfGhI/?igsh=YWJjZA==https://x.com/alice/status/123
```

静态分支推导：

1. 原文不含archive wrapper或无效magnet，进入普通声明转换。冻结参考不会在紧邻的等号后拆X，但本声明的padded-query规则识别 `==https://` 并拆开，后续修尾得到 `transformed == [IG, X]`。
2. bad与transformed不同，不靠任何old==new捷径通过。
3. bad中每个值都在transformed里，因此extras为空。`set(bad) == set(transformed + extras)`成立，集合检查丢失了重复次数。
4. position(IG)在源开头，两个position(X)都指向同一个X；Python稳定排序保留 `[IG, X, X]` 的顺序，最终排序相等检查也成立。

所以按当时源码，该bad存在通向True的路径，虽然产品extract_urls的契约和实现都应去重。现有8个新反证中的 `want + [X]` 所用X不是那些want里的已有成员，不能等价覆盖“重复已有成员”；当前12个mutant也没有dedup变异。这并不否认它们对既定12种变异的约束。

最小修界：声明入口要求new为合法列表并拒绝重复值，且在archive等早返回之前生效；补本例bad的拒绝反证。无需改产品、旧mutant表或放宽字面相邻/源序规则。

## 例二：保留外层URL时仍接受其query内部的裸host

完整输入：

```python
outer = "https://example.com/go?msg=hello,x.com/alice"
text = outer
old = [outer]
correct = [outer]
bad = [outer, "https://x.com/alice"]
```

静态分支推导：

1. 没有archive或magnet特殊分支；冻结ref_links只看到开头一个scheme，故transformed保留完整outer。
2. 新增 `https://x.com/alice` 属于extras。其bare值为 `x.com/alice`，X是已知host；原文匹配前一字符是逗号，通过该分支负向边界，后面是EOF，通过尾边界检查。
3. `extra_positions`直接登记这处query内部的位置。它不会再进入position里仅对完整带scheme匹配执行的nested检查。
4. 结果集合与transformed+extras相同；outer位置0、内部裸host位置在后，bad已按源位置排序，最终可以返回True。

产品 `extract_link_occurrences` 明确对bare匹配执行 `_inside(m.start(), urls)`，已被外层URL覆盖的query文本不会变成独立链接。因此这个分支允许的是声明oracle过宽，不是本轮产品宣布的新功能。

最小修界：筛选extras的来源匹配时，排除仍被保留的外层URL覆盖的位置；应保留独立源位置上的合法bare link，不把所有old长字符串一概当不透明覆盖，避免阻断已经宣布的合法拆分/修尾。补本例bad拒绝反证，原correct保持可接受。无需重写整个oracle或增加候选产品解析调用。

## 其他已核对的边界

本代理静态读取了新archive相邻/换行/去重及源序反证、text=None抽象边界说明，以及原v0.14/v0.16 mutant表和新增v0.18 mutants。对archive/inner字面相邻及当前新源序规则，本轮没有形成其他具体反例；这不是完整性证明，也不是独立确认85 passed/12 mutants的运行结果。

现阶段仅建议修以上两孔。不重新引入old==new无条件捷径，不以候选extract_urls作为独立声明oracle，不扩大为全量fuzz、动态harvest或大规模oracle重构。

## G1后续证据对账（待补）

G1已获root授权先运行上述具体反证呈红，再窄修声明并验绿。本代理等待其最终源码与原始红绿证据，仅只读核对：是否确切包含“重复已有X”和“outer完整保留且query内bare被添加”两例，入口去重是否先于早返回、extras覆盖判断是否保留合法独立bare来源、原archive相邻/源序/text=None及既有mutant约束是否保持。当前没有本代理运行证据，不标已独立复现或已独立验收。

### 已只读核对G1纯函数红证据，修后待补

G1提供 `C:/Users/lvgua/AppData/Local/Temp/og/v018-archive-pure-negative-red.json`，本代理已读取实际JSON。其current_rule_sha256为 `e0f62b7963f2a821e96ca61604a931b629b759802c437880848614eb6a6efba7`；`g3-duplicate`、`g3-covered-bare`中的text/old/new与上文完整两例逐值相同，expected均False，`current_rule_before_g3_fix`均True，确切支持两处原静态推导。执行者是G1，证据标qt_or_kernels为空；本代理仍未运行函数或测试。

该JSON另含old_archive_declaration字段，对应G1将准备稿三处guard逆向还原的合成参考，**不是另一个归档发布版本的独立原始结果**。本节只用current_rule_before_g3_fix两例确认当前准备规则的孔，不用合成参考推断冻结旧GOLDEN/旧发布行为。三种非相邻archive对当前规则已False，属于其他已约束边界；未据此扩展本轮修复。

G1表示等待正在运行的focused快照结束后才改helper/test，计划另补外部同bare位置的阳性和排序反证。此刻修后证据仍待补，不记已修后验收。

### G1正式红绿与最终源码的只读核对

随后G1交付正式反证。2026-11-13本代理已实读以下两个目录的pytest.log、result.json及source-before/after.json，并逐项核对最终源码；没有启动任何函数/pytest：

- `C:/Users/lvgua/AppData/Local/Temp/og/v018-archive-rule-g3red-4`：3 failed、48 deselected、0.47秒；外层exit1，未超时。首个失败正是 `[IG, X, X]`错误返回True，第二个正是query内部裸host被错误添加且返回True，第三个为含外部同bare正确源序被旧声明拒绝。
- `C:/Users/lvgua/AppData/Local/Temp/og/v018-archive-rule-g3green-4`：同3例3 passed、48 deselected、0.41秒；外层exit0，未超时。两次运行各自source前后文件映射、依赖和HEAD都相同，本代理也直接比较了实际before/after清单，不仅复述result字段。

新增正式用例名称与覆盖范围：

1. `test_declaration_refuses_duplicate_result_urls`：正确 `[IG, X]`仍通过，既有X重复和既有IG重复均拒绝，确切覆盖例一。
2. `test_declaration_refuses_bare_url_covered_by_a_retained_outer_url`：先断言产品对outer仅提取自身，再拒绝 `[outer, 'https://x.com/alice']`，确切覆盖例二。
3. `test_declaration_uses_first_uncovered_bare_occurrence_for_source_order`：query内部bare之后放独立完整X，再放外部同bare；要求 `[outer, X, 外部bare]`，拒绝把外部bare排序到X之前。这个阳性保证覆盖过滤不能误删真正外部来源，也不能继续借用内部更早位置通过排序。

最终 `tests/test_v018_link_ends.py` SHA256为 `cf7524bae940b081f1c0e3388e24b75ee927f4c9c3f7a8603da95d807b645514`，与green source清单逐字一致；red带新增测试但未修helper的文件SHA为 `bace7ab0ef14cb72a152ecf6892f5cc691bc5b0bb5c34ba53bfe778f1a0b4f22`。源码确认new重复拒绝位于archive等早返回之前；extras先移除仍被保留new URL字面跨度覆盖的匹配，再选首个剩余位置，因此同时覆盖内部拒绝与外部阳性。原archive相邻条件、text=None抽象边界与条件化相等分支仍在，没有加入old==new无条件捷径。

结论限定为：**两处静态发现已由G1正式反证呈红并窄修验绿，本代理完成其证据/源码的独立只读核对**。不是本代理独立运行复现，不宣称全oracle完整性，也不把这3例扩张为全套通过。G1后续17模块矩阵仍在运行，其最终结果由G1/root另记；原旧GOLDEN/MUTANTS本审查没有改动或重跑。

后续补证：G1通知17模块矩阵完成，本代理又只读其 `C:/Users/lvgua/AppData/Local/Temp/og/v018-archive-rule-focused-4/pytest.log` 尾段和result.json：557 passed、51.72秒、exit0、未超时，source_unchanged与dependencies_unchanged均True，source_map_sha256为 `f9190baf08621205d0b492e822609b92858725608d2ed846ac8d71e2ec9b0c8a`，与green相同。G1宣布该测试文件冻结。本代理没有复跑矩阵；以上只读补证不改变两具体孔之外的审查范围。
