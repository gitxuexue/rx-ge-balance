# RX Balance · 网关飞行台

<img src="app/static/icons/rx-mark.svg" width="68" height="68" alt="RX Balance" />

**在部署之前，看懂每一次 API 请求会发生什么。**

[English](README.md) · [飞行台使用说明](README-FLIGHT-DECK.md) · [许可证](LICENSE)

RX Balance 是面向 Gemini 与 OpenAI 兼容应用的本地优先、非商业网关项目。我们希望把网关从一个难以解释的转发器，变成便于观察、理解和验证的工具。

![RX Balance 中文离线飞行台：限流示例](files/rx-flight-deck-preview-zh.png)

## 30 秒体验

```sh
git clone --branch rx-flight-deck https://github.com/gitxuexue/rx-ge-balance.git
cd rx-ge-balance
python flightdeck.py
```

打开 **http://127.0.0.1:8766**。只需 Python 3.11+，不需要安装依赖、注册账号或填写 API 密钥。中英文一键切换，体验正常响应、429 限流、503 服务不可用、认证失败、流式中断五种场景。

飞行台采用可重复的**模拟事件**，不是实际供应商请求数据。它既是网关的演练环境，也是理解异常行为的入口。

## 真实网关管理台

![RX Balance 管理台，合成调用和趋势数据](files/rx-console-desktop.png)

*以上为真实管理模板运行截图，数据为合成测试记录。[登录页](files/rx-console-login.png) · [移动端](files/rx-console-mobile.png) · [诊断日志](files/rx-console-diagnostics.png) · [网关配置](files/rx-console-config.png)。*

管理台采用独立的 RX 品牌、响应式导航、调用趋势、凭据状态、诊断日志与分组配置。图表与图标本地加载，默认系统字体，不依赖第三方 CDN。当前为开发预览 `0.1.0.dev1`。

真实网关仅建议本机开发体验。使用独立虚拟环境、全新 SQLite 数据库，分别生成强随机管理员令牌与客户端令牌，未配置供应商凭据时保持空列表：

```sh
python -m venv .venv
# 根据操作系统激活新的虚拟环境
pip install -r requirements.txt
cp .env.example .env
# 编辑 .env: DATABASE_TYPE=sqlite, SQLITE_DATABASE=rx-local.db
# AUTH_TOKEN 和 ALLOWED_TOKENS（JSON 数组）必须独立
# API_KEYS=[]、VERTEX_API_KEYS=[] 可在无供应商凭据时启动
python -m uvicorn app.main:app --host 127.0.0.1 --port 8000 --no-access-log
```

打开 `http://127.0.0.1:8000` 登录管理台，后续再按实际授权配置供应商。不自动提交模型请求。MySQL Compose 改为由本 checkout 本地构建，不再使用上游镜像；需自行配置数据库口令。完整应用启动、全新 SQLite、管理登录退出以及空凭据池 503 已在禁止联网环境中实际验证。真实 MySQL 与供应商端到端仍待验收。

## 我们的特色

| 模块 | 作用 |
| --- | --- |
| 网关飞行台 | 双语互动演练，直观理解请求的处理过程 |
| 错误边界 | 提供明确的状态码和经过脱敏的错误信息，保留有效的 Retry-After |
| 请求交付 | Gemini、Vertex、付费图片凭据分别选择；一次请求，不因失败自动改用其他凭据重发 |
| 流式响应 | 检验供应商明确终态；截断或错误帧不重放，客户端取消时关闭流 |
| 图片输入 | 聊天转换支持有大小限制的 PNG、JPEG、WebP 内联数据，不由网关下载远程图片 |
| 文件资源 | 原生 Gemini 文件接口与文件引用强制按客户端隔离；可恢复上传使用不透明会话 |
| 管理后台 | 管理与客户端身份分离、限时服务端会话、同源修改保护 |
| 诊断记录 | 凭据编号、规范化状态与耗时；不保留请求正文 |
| 启动检查 | 区分进程存活与核心服务就绪 |
| 协议层 | 继承 Gemini、OpenAI 兼容及 Vertex Express 聊天适配器，并加入针对性回归验证 |

网关核心保持确定性。将来若引入智能体框架，重点是可选的诊断解释，而非让智能体控制凭据或自行重复提交生成任务。

无可用凭据时直接返回 503，不向供应商发起请求。明确的 401 将对应凭据在内存中隔离；限流、临时故障及资源级权限错误不误判为密钥损坏。管理员可手动重置，配置刷新保留未变更凭据的隔离状态。不自动定时探测密钥。Vertex Express 动态模型发现暂返回 501，不借用其他供应商凭据。原生 Gemini 流需收到明确的候选终态或提示词拦截，OpenAI 兼容流需收到上游 `[DONE]`；异常截断不会被伪装为正常结束。

原生 Files 接口在初始化、分块、状态查询、查看、列表、删除和聊天引用时均须使用同一客户端凭据。返回的上传 URL 仅含本地会话 ID；后续请求通过 `x-goog-api-key`（或 `key`）再次认证。会话一小时失效，完成后不能重放。多文件引用需同属一个客户端及供应商凭据，未知、过期或他人的文件不会回退到其他密钥。历史无归属记录须重新上传；新记录只保存客户端凭据指纹，旧有明确归属的记录仍可由原客户端访问。供应商密钥加密存储仍需完善。

## 管理后台与客户端

真实网关须分别配置独立强随机值：`AUTH_TOKEN` 仅供管理后台，`ALLOWED_TOKENS` 仅供普通 API 客户端；空白或共用的管理令牌不予登录。旧数据库若为共用或空管理令牌，可配置独立的启动环境令牌恢复；已有独立数据库管理令牌仍优先。管理页采用服务端限时会话，退出立即撤销，轮换令牌使其他会话失效；配置接口不再回显管理令牌。原生密钥验证和重置需要管理员会话，单项操作改用 JSON 请求体，不再把密钥放进 URL。管理修改仅允许同源，默认关闭 CORS，可在启动环境配置明确的 `API_CORS_ORIGINS`，不开放跨域 Cookie。单进程运行；非本机环境请使用 HTTPS 与可信反代。供应商密钥及历史数据库仍需受限保管。

## 轻量诊断记录

新增请求和错误日志只保存稳定的 SHA-256 凭据编号（`rx-key-v1:…`）、有限模型及操作标签、状态和耗时，不保存可复用的密钥、原始错误和请求正文。历史日志按同一元数据契约展示，不查询旧请求文本和错误原文，也不改动历史数据库；完整编号可用于搜索，仍在配置中的旧密钥可关联历史记录。统计和删除操作不会在 URL 中传递原始密钥；管理员可用编号进行验证、删除和查看用量，关注列表复制的是编号。数据库错误显示不可用，而不是伪装成零次调用。历史明文与运行所需供应商密钥仍需受限保管，编号不是加密。

## 轻量工程结构

```
离线飞行台                  真实网关（FastAPI）
  模拟场景                    路由 / 认证
  确定性处理                     ↓
  双语交互界面                 请求交付边界
                                ↓
                              供应商适配器
```

FastAPI、HTTPX、python-multipart 支撑轻量回归；安装 SQLAlchemy、databases、aiosqlite 可运行临时真实 SQLite 契约，Jinja2 用于真实模板渲染：

```sh
python -m unittest discover -s tests -q
```

可选真实 Chromium 管理台回归：安装 Playwright，使用其 Chromium 或设置 `RX_CHROME_PATH`，运行 `PYTHONPATH=. python tests/manual/rx_console_browser.py`。仅使用合成数据，不访问外部网络。安装网关依赖后还可运行 `python tests/manual/rx_gateway_smoke.py`，以独立临时 SQLite 和禁止联网环境验证完整应用启动。

离线飞行台可以单独体验。真实网关仍在开发中，其余外部 URL 路径、历史及供应商密钥存储、真实供应商/SDK 集成、端到端断连及完整协议兼容性是正式发布前的重点。详见[飞行台说明](README-FLIGHT-DECK.md)。

## 贡献与致谢

RX Balance 是基于 [Gemini Balance](https://github.com/snailyp/gemini-balance)（作者 snailyp 及其贡献者）二次开发、独立维护的衍生项目。我们保留原始代码渊源、Git 历史、署名及许可，感谢原作者为网关技术打下的基础。[上游 v2.2.8 基线](https://github.com/snailyp/gemini-balance/tree/5512f7ff218a85970ecb643e2d04e44e7de96efd) · [上游安装与配置说明](https://github.com/snailyp/gemini-balance/blob/5512f7ff218a85970ecb643e2d04e44e7de96efd/README_ZH.md)。

本项目遵循 [CC BY-NC 4.0](LICENSE) 许可，仅供非商业用途。项目不代表 Google 或原作者的官方产品或背书。
