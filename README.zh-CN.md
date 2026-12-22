# SoMark Skills

[English](./README.md)

> [SoMark](https://somark.ai) 官方 Skills 合集，涵盖文档解析、图片 OCR 及智能提取 —— 专为 AI Agent 工作流设计。

## 安装

```bash
npx skills add https://github.com/SoMarkAI/skills
```

兼容 Claude Code、Cursor、Cline、OpenCode 及 [40+ 其他 Agent](https://skills.sh)。

---

## Skills 列表

| Skill                         | 说明                                                                                            |
| ----------------------------- | ----------------------------------------------------------------------------------------------- |
| **somark-document-parser**    | 将 PDF、Word、PowerPoint、图片解析为结构化 Markdown、JSON 格式                                  |
| **pdf-online**                | 使用 SoMark 解析一次文档，并发布为可编辑的飞书、钉钉或 Notion 文档、电子表格、数据表或数据库    |
| **PDF 文字层恢复** | 为扫描 PDF 添加可搜索、可复制的文字层，保留原页面外观 |
| **image-parser**              | 图片 OCR 基础能力，输出文本及精确坐标（OCR + 位置感知）                                         |
| **illustrations-local-storage** | 将 SoMark Markdown 中的远程图片持久化为顺序命名的本地 JPEG，并改写 Markdown 图片引用            |
| **get-catalog-tree**          | 提取文档标题层级并生成可复用的嵌套目录 JSON，保留页码与源内容块索引                              |
| **document-diff**             | 比较两份文档，生成结构化差异报告，标注新增、删除和修改内容                                      |
| **contract-reviewer**         | 审查合同风险、不平等条款、缺失条款及关键义务，附风险等级评定                                    |
| **resume-parser**             | 将简历解析为结构化 JSON，并生成有观点的候选人评估报告                                           |
| **tender-analyzer**           | 从招标采购文件中提取资质要求、评分标准、关键截止日期和投标清单                                  |
| **paper-digest**              | 深度解析学术论文，生成涵盖方法、结果、贡献的结构化研究卡片                                      |
| **financial-report-analyzer** | 从年报和财报中提取核心财务指标、风险信号和管理层表述                                            |
| **pitch-screener**            | 以 VC/天使投资人视角筛选创业 Pitch Deck —— 解析演示文稿、联网背调关键信息，生成见面前投资备忘录 |

---

## 功能说明

当你把文档交给 AI Agent 时，SoMark 会将文档解析为结构化 Markdown、JSON 格式，Agent 能基于结构进行准确理解，而不只是处理 OCR 后的纯文本。

image-parser skill 进一步提供每个文本块在原图上的像素坐标，支持字段提取、区域定位和文档自动化等场景。

**支持的输入格式**

| 文件类型 | 扩展名 | 适用技能 |
| --- | --- | --- |
| PDF | PDF | 除 `image-parser` 外的所有解析技能 |
| Word | DOC、DOCX | 除 `image-parser` 和 `pitch-screener` 外的所有解析技能 |
| PowerPoint | PPT、PPTX | `somark-document-parser`、`get-catalog-tree`、`document-diff`、`pitch-screener` |
| Excel | XLS、XLSX、XLSM | 仅 `get-catalog-tree` |
| 常见图片 | PNG、JPG、JPEG、BMP、TIFF、WEBP、HEIC、HEIF、GIF | 所有解析技能 |
| 其他图片 | JP2、DIB、PPM、PGM、PBM、XPM、TGA、DDS、XBM | `somark-document-parser`、`get-catalog-tree` |

上表适用于直接调用 SoMark API 的 10 个解析技能。使用 OXR 免费服务时，脚本仅接受 PDF、PNG、JPG、JPEG、BMP、TIFF、WEBP，且仍受各技能的格式限制。TIFF 图片请使用 `.tiff` 扩展名。

**触发示例：**

- “帮我解析这个 PDF”
- “把这个 PDF 发布到飞书、钉钉或 Notion，并转换为可编辑文档”
- “提取这份合同的关键条款”
- “帮我审查这份合同，找出风险点”
- “解析这份简历，给我一个候选人评估”
- “分析这份年报”
- “总结我刚上传的论文”
- “这两份文档有什么变化？”
- “分析这份招标文件，资质要求是什么？”
- “把这个文档转成 Markdown”
- “提取这个文档的目录树”
- “把这个 SoMark JSON 转成嵌套文档大纲”
- “这张图片里写了什么？”
- “提取这张图片中所有文字及坐标”
- “找出发票上的金额以及它在图片中的位置”

---

## 可选解析功能

两个功能默认都关闭，只有你提出要求时 Agent 才会打开。大多数文档不需要。

| 功能 | 什么时候需要 | 可以这样说 | 打开后的变化 |
| --- | --- | --- | --- |
| 旋转检测（`enable_page_rotate`） | 扫描件或拍照的页面横着、倒着，或者解析出来文字错乱、顺序不对 | “页面是倒的，打开旋转检测再解析” | 解析前先把页面转正，返回的坐标仍以原页面为准 |
| 字符级回溯（`enable_word_tracing`） | 需要逐字定位，例如在原文上高亮某个词、点击跳转到原文位置 | “解析这个文件，打开字符级回溯” | 保存的 JSON 文件里多出每个字符的坐标，文件会增大数倍 |

- 页面方向不对时，请在解析前就说明：同一个文件重新解析会再次消耗额度。
- 支持的 Skill：`somark-document-parser`、`image-parser`、`document-diff`、`contract-reviewer`、`resume-parser`、`tender-analyzer`、`paper-digest`、`financial-report-analyzer`、`pitch-screener`。
- OXR 免费服务不支持这两个功能：打开后会被忽略，文档照常解析。需要时请使用官方 API。
- 私有部署需要自身支持这两个功能。

---

## 配置

每台机器登录一次，所有 Skill 共用。首次使用时 Skill 会引导你：在浏览器打开 SoMark 授权页，选择项目并同意即可。

也可以自己登录。在任意一个带有 `somark_auth.py` 的已安装 Skill 目录下运行：

```bash
pip install keyring
python somark_auth.py login --region cn       # 中国大陆（somark.cn）
python somark_auth.py login --region global   # 中国大陆以外（somark.ai）
```

`python somark_auth.py usage` 查看剩余页数和各项目用量，`python somark_auth.py status` 查看当前使用的登录，`python somark_auth.py logout` 撤销登录。登录只保存在系统凭据库（Windows 凭据管理器、macOS 钥匙串、Secret Service），不会写入文件。

**没有浏览器或系统凭据库的环境**（容器、CI）：在 [somark.cn](https://somark.cn) 或 [somark.ai](https://somark.ai) 创建 API Key，在终端或 Agent 设置中配置环境变量 `SOMARK_API_KEY`。登录和 API Key 同时存在时，使用后配置的那一个。

**私有部署**请先用 `python somark_auth.py use private --url https://your-host/api/v1` 或 `SOMARK_BASE_URL` 配置可信的 HTTPS 地址。`--base-url` 不能临时指定其他私有服务。切换后请把私有服务的密钥改配到 `SOMARK_PRIVATE_API_KEY`，仅官方服务使用 `SOMARK_API_KEY`。私有服务免密时请取消这两个密钥变量。仅本机回环地址支持 HTTP。解析请求不跟随重定向，单次响应上限为 128 MiB。

**免费额度：** SoMark 提供免费解析额度：
- 中国大陆：前往 [购买页面](https://somark.cn/workbench/purchase)
- 中国大陆以外：前往 [购买页面](https://somark.ai/studio/purchase)

按页面说明领取。

---

## 为什么选择 SoMark

多数 Agent 处理文档效果不理想，是因为原始 PDF/图片数据会丢失结构。SoMark 会保留：

- **标题层级** —— Agent 能正确理解章节结构
- **表格** —— 完整还原，而不是被压平成普通文本
- **公式与图表** —— 转为 LaTeX 或准确描述
- **多栏排版** —— 保持正确阅读顺序

效果是：Agent 基于清晰结构回答，更准确、更有上下文，而不是从乱码中“猜测”。

---

## 使用限制

| 限制项     | 上限   |
| ---------- | ------ |
| 单文件大小 | 200 MB |
| 单文件页数 | 300 页 |
| 账号 QPS   | 4      |

---

## License

MIT
