# TG 公开频道/群组搜索引擎 Bot (`@sosogaybot`)

## 目录说明
- `bot.py`：Telegram 搜索 Bot（支持私聊关键词搜索、分页按钮、`/about` 说明与 `@sosogaybot 关键词` 内联搜索）
- `indexer.py`：公开频道抓取器（从 `seeds.txt` 与已有库轮转扩散外链，写入 `data/tg_search.db`）
- `schema.sql`：SQLite + FTS5 全文索引表结构
- `.github/workflows/crawl.yml`：GitHub Actions 定时增量抓库并自动提交 `data/tg_search.db`
- `Dockerfile`：云端容器部署配置

## 快速启动
1. 在仓库 `Settings -> Secrets and variables -> Actions` 或云端环境变量中设置 `BOT_TOKEN`。
2. 在 GitHub Actions 中手动触发一次 **Crawl Public TG Channels** 生成初始 `data/tg_search.db`。
3. 部署 `Dockerfile` 或运行 `python bot.py` 启动 Bot 服务。

