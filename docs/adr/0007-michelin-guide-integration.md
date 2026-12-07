# ADR 0007：米其林餐厅数据接入与商户体系打通

- **状态**：Accepted
- **日期**：2026-11-18

## 背景

系统需要拓展香港（Hong Kong）、新加坡（Singapore）与澳门（Macau）三地的米其林指南（Michelin Guide）餐厅数据。
米其林官方网站 (`guide.michelin.com`) 处于 AWS WAF 保护之下（返回 HTTP 202 动态 JS Challenge），且其 Algolia 搜索密钥受 Referer 域锁定保护。
与小红书等非结构化 UGC 笔记不同，米其林指南数据本身即为权威、高保真的客观事实数据（包含官方星级、奖项、精确经纬度、地址、菜系、价格档位、专家评语等），不需要也不应该通过大语言模型进行启发式实体抽取或证据子串比对（对比 ADR 0002）。
下游体系（飞书推送 Agent、阅读器 Web 前端、Merchants MCP）均已深度围绕 PostgreSQL 的 `merchants` 主表及分类/标签字典构建。

## 决策

1. **采集途径采用权威开源镜像同步**：
   - 复用经全球开发者验证的米其林榜单镜像源（如 `ngshiheng/michelin-my-maps` CSV 数据集，由 GitHub 自动化工作流与数据科学社区持续维护），通过 `scripts/michelin.py` 实现定时/按需幂等同步。
   - 严格过滤目标地区：香港（`Hong Kong` / `HK`）、新加坡（`Singapore` / `SG`）与澳门（`Macau` / `MO`，兼容 `Macao` 拼写并归一化为 `Macau`）。

2. **数据存储采用“原始镜像表 + 规范商户表晋级”双层模型**：
   - **原始事实表** `michelin_restaurants`：完整保存原始数据字段（`restaurant_id`、`name`、`address`、`location`、`city`、`price`、`cuisine`、`longitude`、`latitude`、`phone_number`、`url`、`website_url`、`award`、`green_star`、`facilities_services`、`description`、`source_hash` 等），保持客观记录可追溯。
   - **统一商户晋级**：同步时自动幂等写入/更新统一商户表 `merchants`：
     - `merchant_id` 规范格式：`michelin:<city_code>:<slug>`（例如 `michelin:hk:8-half-otto-e-mezzo-bombana`、`michelin:mo:jade-dragon`）。
     - 置信度固定为 `confidence = 1.0`（权威平台事实）。
     - 自动关联通用分类 `dining.restaurant`（餐厅）。
     - 自动映射并关联细分标签：`michelin`（米其林通用）、`michelin_3_star`（三星）、`michelin_2_star`（二星）、`michelin_1_star`（一星）、`bib_gourmand`（必比登推介）、`michelin_selected`（米其林入选）。
     - **片区（`district`）提取规则**：
       - 香港沿用原有地址尾段校验规则提取片区（如 `Central`）；
       - 澳门剥离地址末尾的 `Macau SAR` / `Macao SAR` 与 `Macau` / `Macao` 后，通过白名单精准提取片区（`Cotai`、`Taipa`、`Coloane`、`NAPE`），避免将澳门半岛的街道名误提取为片区；
       - 新加坡地址多以邮编结尾，默认留空。

3. **推送与下游无缝复用**：
   - 不开发专有推送逻辑，完全复用现有 `push_records`（`entity_type = 'merchant'`）与 `scripts/push_agent.py`。
   - 增量入库的米其林餐厅将直接进入飞书生活与美食情报简报，由推送 Agent 自动生成精炼富文本卡片。

## 影响

- 彻底规避网络爬虫人机挑战风险与合规红线，无需启动重量级无头浏览器逆向 WAF。
- 0 大模型抽取成本与 0 幻觉风险，数据处理效率达到毫秒级。
- 100% 复用既有 `merchants` 表、FastAPI 读取接口、前端阅读器、MCP 工具及飞书推送流水线，符合“以复用存量为荣，以新增冗余为耻”的工程准则。
- `source_hash` 变更检测保证同步与推送的双重幂等性，重复拉取相同数据不会触发重复推送。
