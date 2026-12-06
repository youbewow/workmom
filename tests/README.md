# tests/ 说明（重要：这里跑一次可能烧额度）

本目录**不是** pytest 用例集，三个脚本都是「手动执行的集成脚本」，
模块顶层就会发真实请求。跑之前先看这张表，别在电量/额度紧张时乱点。

| 脚本 | 打法 | 会不会烧额度 | 什么时候跑 |
| --- | --- | --- | --- |
| `test_relay.py` | `python tests\test_relay.py --url http://127.0.0.1:18793` | 部分会：它含真流型 chat（C/D/E）与并发（G）、持续用量（H），**默认全跑=烧** | 改过继电器/协议层后先跑只读段（A `/health`、B 非流型），确认没崩再跑全量 |
| `test_e2e_slim.py` | `python tests\test_e2e_slim.py` | **会**：构造 1800+900 字符 system 与 2500 字符重复内容走真实对话 | 只想验「瘦身/去重」逻辑生效时，挑低峰跑一次 |
| `test_slim_real.py` | `python tests\test_slim_real.py` | **会**：真打模型对比瘦身前后 | 同 `test_e2e_slim.py`，非必要不跑 |

## 日常推荐

- 只想知道「还活着吗」→ 跑 `python tools\health_check.py`，全程只读、不花钱。
- 想清日志/截图 → `python tools\clean_logs.py`（默认 dry-run，加 `--yes` 才真删）。
- 真要跑集成测试 → 先确认当前号额度够，再挑一个脚本跑，别三个连着跑。

## 为什么用 pytest.ini 忽略本目录

`pytest.ini` 里写了 `addopts = --ignore=tests`。
原因就是上面那句：这三个文件一被 pytest 收集就会立刻执行顶层代码，
真金白银地打模型。想用 pytest 跑自己的单测，把用例放 `tools/` 或另建目录。
