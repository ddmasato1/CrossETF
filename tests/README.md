# 测试目录

v1.10.0 共 60 项回归，包含 12 项综合验收、5 项行情并发检查、43 项 unittest 测试。使用 Python 3.11 标准库和 Node.js 内置模块，无需安装依赖。上游由 mock 模拟，HTTP 检查使用本机临时端口。

| 目录 | 覆盖内容 |
| --- | --- |
| `acceptance/` | 核心业务与页面结构综合验收 |
| `market/` | 行情并发、原油、ETF年初至今涨幅 |
| `signals/` | 每日定投状态机、确认次数与持久化恢复 |
| `http/` | 路由、查询参数、状态码、历史下载及接口隔离 |
| `core/` | JSON原子写入、失败恢复与并发文件事务 |

在最终提交前，从项目根目录集中执行：

```bash
./scripts/run_tests.sh
```

该入口先运行原有的综合验收与行情并发脚本，再通过 unittest 发现其他用例；任何一步失败都会停止。两个原有脚本使用函数和断言组织，单独执行可避免被 unittest 发现机制漏掉。

单独执行某类或某个测试模块时，同样从项目根目录使用包路径：

```bash
python3 -m unittest -v tests.http.test_routes
python3 -m tests.acceptance.test_review_criteria
python3 -m tests.market.test_market_concurrency
```

测试文件中的模块导入和 mock 目标必须使用 `app.*` 的实际业务模块路径。不要直接运行嵌套目录中的 `.py` 文件，也不要为测试修改 `sys.path`。开发期间按约定不逐次运行测试。

## 属性测试与性能复测

集中测试会发现各目录的 `test_properties.py`。页面用例沿用现有 Node.js，执行实际 setup 和排序、测算逻辑，无 npm 依赖。覆盖映射、反例与测量方法见[验证记录](../docs/performance-invariants.md)。

```bash
python3 -m tests.benchmark
python3 -m tests.benchmark --http
```

第二条包含本机临时端口的 HTTP 往返。对照旧版时，将相同的 tests/benchmark.py 放入旧版临时副本，分别从各自根目录运行。基准只在临时目录写入模拟档案。

浏览器验证独立运行。执行 `python3 -m tests.preview`，在隔离的浏览器上下文打开输出的本机地址，运行 [browser.js](browser.js)。该脚本会在预览页切换主题和详情偏好。Vue 和 Tailwind 沿用项目 CDN。完成后按 Ctrl+C 关闭预览。
