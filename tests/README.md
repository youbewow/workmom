# tests/ 说明（pytest 三层隔离：默认不联网、不花钱）

本目录现在是**真正的 pytest 用例集**，配三档 marker 分层，默认只跑离线档。
旧版 `pytest.ini` 靠 `addopts = --ignore=tests` 把整个目录忽略掉，导致
pytest 实际收集 0 个用例 —— 那等于没有测试。现在改成"分层"，而不是"忽略"。

## 三档 marker

| marker | 会不会花钱 | 依赖什么 | 怎么跑 |
| --- | --- | --- | --- |
| `offline` | **绝不花钱** | 纯静态分析 / 纯内存数据，不连任何端口 | 默认就跑（`pytest` 不加参数包含它） |
| `local` | **绝不花钱** | 需要本机真实文件（只读），如 `data/accounts/*.info`、`config.json` | `pytest -m local` |
| `network` | **会烧额度** | 真打上游 WorkBuddy | `set WM_ALLOW_NETWORK=1` 后 `pytest -m network` |

`pytest.ini` 里的默认值是 `addopts = -m "not network and not local"`，
即：**裸跑 `pytest` 永远不会碰网络、不会碰你的真账号**。这是硬护栏，
不依赖谁记得加参数。

## 手动集成脚本（仍保留，不进 pytest 收集）

`conftest.py` 用 `collect_ignore` 排除了下面三个老脚本，它们模块顶层就会发真实请求。
它们照旧手动跑，别交给 pytest：

| 脚本 | 打法 | 会不会烧额度 |
| --- | --- | --- |
| `test_relay.py` | `python tests\test_relay.py --url http://127.0.0.1:18793` | 部分会：真流型 chat（C/D/E）、并发（G）、持续用量（H） |
| `test_e2e_slim.py` | `python tests\test_e2e_slim.py` | **会**：1800+900 字符 system 与 2500 字符重复内容走真实对话 |
| `test_slim_real.py` | `python tests\test_slim_real.py` | **会**：真打模型对比瘦身前后 |

## 现有离线用例

| 文件 | 管什么 |
| --- | --- |
| `test_security_fence.py` | 0.8.23 本地围栏不退化：Host 校验、Origin 校验、`_fence_deny` 不带 ACAO、全文件禁止 `ACAO:*` |
| `test_config_schema.py` | `config.json` / `config.example.json` 合法且示例不含凭证；打印两者键漂移（只报告不失败） |
| `test_fake_wb_sandbox.py` | fake_wb 假登录位自检；`-m local` 时遍历本机全部真实 `.info` 比对键集 |

## 真账号保护（autouse）

`conftest.py` 里有一个 autouse 的 `guard_real_accounts`：整个 session 前后
对 `data/accounts/*.info` 算 sha256，**任何文件被改动就让测试失败**。
这是防止测试手滑写坏真实登录位的最后一道闸。
调试时确实需要改，可用 `set WM_ACCOUNT_GUARD=warn` 降级成告警。

## fake_wb 沙盒（`tests/fixtures/fake_wb/`）

造一个假 WorkBuddy，让贡献者不用登自己的号也能测切号逻辑。

- `info_factory.py` —— 生成结构等价的假 `.info`。实测本机 9 个真实账号后建模：
  account 段 **21 个必需键 + 4 个可选键**（`loginMethod` / `avatarUrl` /
  `wechatOpenId` / `mpOpenId`，随微信登录增减），auth 段固定 10 键。
  敏感字段用 `{"$wbEncrypted": 1, "envelope": <base64>}` 包裹，形似而不可解。
- `server_stub.py` —— HTTP/CDP 桩，**骨架已就位但尚未接线**，后续用于覆盖
  HTTP 三协议正常/错误样本与 CDP `/json/version`、拒绝、超时。

沙盒落在 `tmp_path` 下，`workmom` 的 `config.wb_dir` 指向它即可跑通链路，
全程不碰真实 `data/accounts/`。

## 跑法速查

```powershell
cd D:\workmom
python -m pytest                      # 离线档，安全，日常提交前跑
python -m pytest -m local             # 加跑本机真实文件比对（只读）
python -m pytest -q --lf              # 只跑上次失败的
```

## 已知环境坑

- `server.py` 带 UTF-8 BOM，用 `ast.parse` 前必须用 `encoding="utf-8-sig"` 读，
  否则报 `SyntaxError: invalid non-printable character U+FEFF`。`server_source`
  fixture 已处理。
- 本机未装 pytest 时：`python -m pip install pytest`（用的是 Python311）。
- Git 输出经过管道（`|`）传给下一个进程时可能被吞，统计类命令建议
  `git ls-files > tmp.txt` 再读文件，别直接 `| Measure-Object`。
